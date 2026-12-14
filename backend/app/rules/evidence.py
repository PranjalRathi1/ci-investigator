"""The evidence gate: the LLM proposes, these rules decide. Pure Python, zero LLM calls.

The gate works from FACTS (the tools' structured data), never from the LLM's text. A fact that no
tool call fetched yet is fetched here through the same tool functions (and the same tool cache) and
recorded as "fetched by verifier". Every rule check is recorded as {rule, passed, detail}.

Rules v2 (per failing test; a failed job without test results is its own subject):
- environment (high): the failed step ran before the tests (setup/install), OR the excerpt shows an
  install/setup error (pip resolution, ModuleNotFoundError while installing, registry/network, disk full).
- environment (medium, only when the LLM proposed environment): dependency drift. Tests ran; the innermost
  traceback frame is inside an installed package (site-packages, dist-packages, a Python installation), not a
  repo file; no file changed since the last green run is linked to the test; the test was stable before the
  window; no pass and fail on one commit (see dependency_drift).
- A file is LINKED to the test when it is in the test's traceback, or the test file imports it directly
  or through other repo-local modules (read with ast, at most 3 imports deep), e.g.
  test_cart.py → shop/cart.py → shop/pricing.py.
- A change to a .py file is FUNCTIONAL when the file's AST differs between the two commits once module,
  class and function docstrings are removed (comments are not in the AST). A docstring-only or
  comment/formatting-only change is behaviour-neutral and is not evidence. A file that cannot be compared
  (not parsable, added/removed, unreadable, too long) counts as functional: the conservative side.
- regression (high): a last green run exists; the suspected file changed FUNCTIONALLY between it and this
  run; it is linked to the test; and the test was stable before the window (it passed in >= 3
  consecutive runs up to the last green run). Older failures that were fixed (e.g. reverted) don't matter.
- regression (medium): the suspected file changed functionally in the green->red diff, but another
  condition is missing.
- A failure is EXPLAINED when the test file or a file it imports (as above) changed FUNCTIONALLY between
  the previous attempt where the test passed and the failing commit. Flaky rules count only UNEXPLAINED
  failures.
- flaky (high): the test passed and failed on the same commit in comparable attempts.
- flaky (medium): >= 2 unexplained failures (on different commits), an unexplained failure rate of
  5%..60%, test file unchanged.
- suspected_flaky (low): the LLM says flaky, but only one failure is not explained by a code change.
- otherwise: insufficient_evidence.
The gate may lower the LLM's classification but never raise it beyond what the rules prove. Two facts
outrank any proposal: a setup/install failure (environment) and a pass+fail on one commit (flaky).
One guarantee outranks every flaky rule: a test that QUALIFIES AS A REGRESSION (a last green run, and a
file changed functionally since then that is linked to the test; high when the test was also stable before) is never
flaky or suspected_flaky, whatever the LLM proposed. If the LLM named no such file, the gate finds it.
"""

import ast
import asyncio
import json
import posixpath
import re
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from app.agent.schemas import DependencyDrift, Finding, LineRange, RuleCheck, SetupFix, TestDiagnosis
from app.github.log_extract import REDACTED
from app.mcp_server.schemas import check_relative_path

RECOMMENDED_ACTIONS = {
    "regression": "fix",
    "flaky": "rerun",
    "suspected_flaky": "rerun",
    # replaced by the setup diagnosis' exact instruction when there is one (see judge)
    "environment": "Fix the setup step that failed (its error is in the log), then run the checks again.",
    "insufficient_evidence": "human review",
}
FLAKY_RATE_MIN, FLAKY_RATE_MAX = 0.05, 0.60
STABLE_STREAK_MIN = 3   # consecutive passing runs up to the last green run
MAX_IMPORT_DEPTH = 3    # test file → depth 1 → depth 2 → depth 3 (depth-3 modules are matched, not read)
MAX_IMPORT_FILES = 12   # file reads per test for its import graph (cycle-safe: each file is read once)
MAX_COMPARED_CHANGES = 12  # (file, before, after) comparisons per test; beyond that a change counts as functional
MAX_COMPARED_LINES = 600   # a longer file is not compared (its change counts as functional)
MAX_CONCURRENT_FETCHES = 4  # verifier fetches in flight at once (independent ones run concurrently)

# Install/setup failures: specific enough not to match ordinary test output.
INSTALL_PATTERNS = [
    (re.compile(r"ResolutionImpossible|Cannot install .* because these package versions have conflicting"),
     "pip dependency resolution error"),
    (re.compile(r"Could not find a version that satisfies the requirement|No matching distribution found"),
     "pip could not find a package version"),
    (re.compile(r"ERROR: Could not install packages|Failed building wheel|subprocess-exited-with-error"),
     "package installation failed"),
    (re.compile(r"(pypi\.org|files\.pythonhosted\.org|registry\.npmjs\.org|ghcr\.io|docker\.io).*"
                r"(timed out|Connection|Errno|HTTP error 5\d\d|503|502|Temporary failure)", re.I),
     "package registry / network error"),
    (re.compile(r"Could not fetch URL|Temporary failure in name resolution|Could not resolve host", re.I),
     "network error while fetching dependencies"),
    (re.compile(r"No space left on device|ENOSPC"), "disk full"),
]
_MODULE_NOT_FOUND = re.compile(r"ModuleNotFoundError: No module named")
_NUMBERED_LINE = re.compile(r"^\s*\d+ \| ?")
_TRACEBACK_PATH = re.compile(r"(?<![\w/.-])([\w.-]+(?:/[\w.-]+)*\.py)\b")  # relative paths only


# ---------------------------------------------------------------- imports

def module_of(path: str) -> set[str]:
    """Dotted module names a file can be imported as (with and without a leading src/)."""
    stem = path[:-3] if path.endswith(".py") else path
    if stem.endswith("/__init__"):
        stem = stem[: -len("/__init__")]
    names = {stem.replace("/", ".")}
    if stem.startswith("src/"):
        names.add(stem[4:].replace("/", "."))
    return names


def import_statements(numbered_code: str, path: str | None = None) -> list[tuple[str, list[str]]]:
    """(module, imported names) for each import in a (possibly partial) file shown as "NN | line":
    ``import a.b`` gives ("a.b", []), ``from a import b, c`` gives ("a", ["b", "c"]). Relative imports
    are resolved against ``path`` (skipped without it). Each statement is parsed on its own with ast,
    so a cut-off file still works."""
    lines = [_NUMBERED_LINE.sub("", line, count=1) for line in numbered_code.splitlines()]
    package = posixpath.dirname(path).split("/") if path and posixpath.dirname(path) else []
    if package[:1] == ["src"]:
        package = package[1:]
    out: list[tuple[str, list[str]]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if re.match(r"^\s*(import|from)\s+[\w.]", line):
            statement = line.strip()
            while statement.count("(") > statement.count(")") and i + 1 < len(lines):
                i += 1
                statement += " " + lines[i].strip()
            try:
                node = ast.parse(statement).body[0]
            except (SyntaxError, IndexError):
                i += 1
                continue
            if isinstance(node, ast.Import):
                out += [(alias.name, []) for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [alias.name for alias in node.names if alias.name != "*"]
                if not node.level and node.module:
                    out.append((node.module, names))
                elif node.level and path is not None and node.level - 1 < len(package):  # not past the top
                    base = package[: len(package) - (node.level - 1)] + ([node.module] if node.module else [])
                    if base:
                        out.append((".".join(base), names))
        i += 1
    return out


def imports_from_code(numbered_code: str) -> list[str]:
    """Absolute module names a file imports, flattened (``from a import b`` gives a and a.b)."""
    modules: list[str] = []
    for module, names in import_statements(numbered_code):
        modules += [module] + [f"{module}.{name}" for name in names]
    return list(dict.fromkeys(modules))


def chain_text(chain: list[str]) -> str:
    """"test_cart.py → shop/cart.py → shop/pricing.py" (the test file by its name, then repo paths)."""
    return " → ".join([posixpath.basename(chain[0])] + chain[1:])


@dataclass
class ImportGraph:
    """Repo-local modules the test file imports, directly or through other repo modules."""
    test_file: str
    modules: dict[str, tuple[str, int]] = field(default_factory=dict)  # module -> (file importing it, depth)
    importer: dict[str, str] = field(default_factory=dict)  # file that was read -> the file importing it
    complete: bool = True  # False when MAX_IMPORT_FILES cut the walk short

    @classmethod
    def direct(cls, test_file: str, modules: list[str]) -> "ImportGraph":
        """Only what the test file imports itself (no files read)."""
        graph = cls(test_file)
        for module in modules:
            graph.add(module, test_file, 1)
        return graph

    def add(self, module: str, importer: str, depth: int) -> None:
        self.modules.setdefault(module, (importer, depth))

    def chain_to(self, path: str) -> list[str] | None:
        """Files from the test file to ``path`` along the imports (shortest first found), or None."""
        if path == self.test_file:
            return [path]
        hits = [self.modules[m] for m in module_of(path) if m in self.modules]
        if not hits:
            return None
        importer = min(hits, key=lambda hit: hit[1])[0]
        chain = [path]
        while importer != self.test_file and importer not in chain and len(chain) <= MAX_IMPORT_DEPTH:
            chain.append(importer)
            importer = self.importer.get(importer, self.test_file)
        return [self.test_file] + chain[::-1]


def _local_tops(paths: set[str]) -> tuple[set[str], list[str]]:
    """Top-level module names of known repository paths, and the source roots ("" and maybe "src/")."""
    tops, roots = set(), [""]
    for path in paths:
        parts = path.split("/")
        if parts[0] == "src" and len(parts) > 1:
            if "src/" not in roots:
                roots.append("src/")
            parts = parts[1:]
        if len(parts) > 1 or parts[0].endswith(".py"):
            tops.add(parts[0].removesuffix(".py"))
    return tops, roots


def _candidates(module: str, roots: list[str], known: set[str]) -> list[str]:
    """Files ``module`` may live in; a known path or a known package directory goes first."""
    out: list[str] = []
    for root in roots:
        base = root + module.replace(".", "/")
        as_module, as_package = f"{base}.py", f"{base}/__init__.py"
        if as_module in known:
            out.append(as_module)
        elif any(path.startswith(base + "/") for path in known):
            out.append(as_package)
        else:
            out += [as_module, as_package]
    return out


FileReader = Callable[[str], Awaitable[str | None]]


async def build_import_graph(test_file: str, read: FileReader, known_paths: set[str]) -> ImportGraph | None:
    """Follow the test file's imports breadth first, at most MAX_IMPORT_DEPTH deep, reading files with
    ``read`` (numbered code, or None when the file does not exist). Only modules inside the repo are
    followed: their top-level name is the top of a known repository path (the test file, changed files,
    traceback paths). None when the test file itself cannot be read.

    One depth level at a time: the modules every file of a level imports are looked up together (the graph
    is the same as a one-file-at-a-time walk: modules are added in the same order, and the same files read)."""
    texts: dict[str, str | None] = {}
    reserved: set[str] = set()  # paths given one of the MAX_IMPORT_FILES reads (before the read returns)
    graph = ImportGraph(test_file)

    async def read_once(path: str) -> str | None:
        if path not in texts:
            if path not in reserved:
                if len(reserved) >= MAX_IMPORT_FILES:
                    graph.complete = False
                    return None
                reserved.add(path)
            texts[path] = await read(path)  # the same path read twice at once is one fetch (EvidenceSource)
        return texts[path]

    code = await read_once(test_file)
    if code is None:
        return None
    tops, roots = _local_tops(known_paths | {test_file})

    async def resolve(module: str) -> tuple[str, str] | None:
        for candidate in _candidates(module, roots, known_paths):
            text = await read_once(candidate)
            if text is not None:
                return candidate, text
        return None

    async def targets_of(module: str, names: list[str]) -> list[tuple[str, str]]:
        """The files ``from module import names`` brings in: the module, or a package and its submodules."""
        candidates = _candidates(module, roots, known_paths)
        if candidates and all(c.endswith("/__init__.py") for c in candidates):
            # a known package directory: its names are probably submodules, so they are looked up with it
            found, *subs = await gather_ordered([resolve(module)] + [resolve(f"{module}.{n}") for n in names])
            return [t for t in [found, *subs] if t]
        found = await resolve(module)
        targets = [found] if found else []
        if found is None or found[0].endswith("/__init__.py"):  # a package: names may be submodules
            subs = await gather_ordered([resolve(f"{module}.{name}") for name in names])
            targets += [sub for sub in subs if sub]
        return targets

    visited, level = {test_file}, [(test_file, code)]
    for depth in range(MAX_IMPORT_DEPTH):
        work: list[tuple[str, str, list[str]]] = []  # (importing file, module, names), in walk order
        for path, text in level:
            for module, names in import_statements(text, path):
                if module.split(".")[0] not in tops:
                    continue  # stdlib or third-party
                parts = module.split(".")
                for name in [module] + [".".join(parts[:i]) for i in range(1, len(parts))]:
                    graph.add(name, path, depth + 1)  # importing a.b also imports the package a
                for name in names:
                    graph.add(f"{module}.{name}", path, depth + 1)  # "from a import b": b may be a module
                if depth + 1 < MAX_IMPORT_DEPTH:  # the deepest level is matched by name, not read
                    work.append((path, module, names))
        if not work:
            break
        found = await gather_ordered([targets_of(module, names) for _path, module, names in work])
        level = []
        for (path, _module, _names), targets in zip(work, found):
            for file, text in targets:
                if file not in visited:
                    visited.add(file)
                    graph.importer[file] = path
                    level.append((file, text))
    return graph


# ---------------------------------------------------------------- behaviour-neutral changes

@dataclass(frozen=True)
class Change:
    """How one .py file changed between two commits."""
    functional: bool
    note: str  # "docstring only: behaviour-neutral", "not parsable as Python: treated as functional", ...


FUNCTIONAL = Change(True, "the code differs, not only docstrings")


def _without_docstrings(tree: ast.Module) -> ast.Module:
    for node in list(ast.walk(tree)):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                    and isinstance(first.value.value, str):
                node.body = node.body[1:]
    return tree


def classify_change(before: str, after: str) -> Change:
    """Compare two versions of a Python file by their ASTs (no line/column attributes), with and without
    docstrings. A file that does not parse is a functional change: we can't show it is neutral."""
    try:
        trees = [ast.parse(text) for text in (before, after)]
    except (SyntaxError, ValueError, RecursionError):
        return Change(True, "not parsable as Python: treated as functional")
    full = [ast.dump(tree, include_attributes=False) for tree in trees]
    code = [ast.dump(_without_docstrings(tree), include_attributes=False) for tree in trees]
    if code[0] != code[1]:
        return FUNCTIONAL
    if full[0] != full[1]:
        return Change(False, "docstring only: behaviour-neutral")
    return Change(False, "comments or formatting only: behaviour-neutral")


# ---------------------------------------------------------------- facts

@dataclass
class SubjectFacts:
    """Everything the rules look at for one subject (a failing test, or a failed job with no tests)."""
    subject: dict  # id, kind, job_id, job_name, step_name
    failed_before_tests: bool | None = None
    tests_ran: bool = True
    excerpt_lines: list[str] = field(default_factory=list)
    history: dict | None = None  # get_test_history data
    compare: dict | None = None  # compare_commits data
    compare_untrusted: dict | None = None  # its commit messages and patches
    traceback_text: str | None = None  # get_log_excerpt(test_id) text
    imports: ImportGraph | None = None  # None: the test file could not be read
    changes: dict[tuple[str, str, str], Change] = field(default_factory=dict)  # (path, base sha, head sha)
    fetched_by_verifier: list[str] = field(default_factory=list)
    verifier_calls: list[tuple[str, dict]] = field(default_factory=list)  # (tool, args), in sequential order
    notes: list[str] = field(default_factory=list)

    @property
    def test_file(self) -> str:
        return self.subject["id"].split("::")[0]

    def change(self, path: str, base: str | None, head: str | None) -> Change | None:
        """How ``path`` changed from ``base`` to ``head``; None if it was not compared (then the rules
        treat the change as functional)."""
        return self.changes.get((path, base or "", head or ""))

    def window_change(self, path: str) -> Change | None:
        window = (self.compare or {}).get("window") or {}
        return self.change(path, window.get("base_sha"), window.get("head_sha"))


def is_functional(change: Change | None) -> bool:
    return change is None or change.functional


def in_traceback(path: str, traceback_text: str | None) -> bool:
    return bool(path and traceback_text and (
        path in traceback_text or any(m in traceback_text for m in module_of(path))))


def link_of(facts: SubjectFacts, path: str) -> str | None:
    """How ``path`` is linked to the test, in words ("in the test's traceback", "imported by the test
    (test_cart.py → shop/cart.py → shop/pricing.py)"), or None."""
    parts = []
    if in_traceback(path, facts.traceback_text):
        parts.append("in the test's traceback")
    chain = facts.imports.chain_to(path) if facts.imports else None
    if chain and len(chain) > 1:
        parts.append(f"imported by the test ({chain_text(chain)})")
    return " and ".join(parts) or None


def linked_changes(facts: SubjectFacts) -> list[str]:
    """Python files changed between the last green run and this run that are linked to the test, best
    first: functional changes before behaviour-neutral ones, then in the traceback, then the shortest
    import chain. The test file itself is not a suspect."""
    compare = facts.compare or {}
    if not compare.get("last_green_run"):
        return []
    found = []
    for f in compare.get("files") or []:
        path = f["filename"]
        if path == facts.test_file or not path.endswith(".py") or not link_of(facts, path):
            continue
        chain = facts.imports.chain_to(path) if facts.imports else None
        found.append((0 if is_functional(facts.window_change(path)) else 1,
                      0 if in_traceback(path, facts.traceback_text) else 1, len(chain or ()) or 99, path))
    return [path for *_, path in sorted(found)]


# ---------------------------------------------------------------- individual rules

def environment_checks(facts: SubjectFacts) -> tuple[bool, list[RuleCheck]]:
    step = facts.subject.get("step_name")
    before = facts.failed_before_tests is True
    checks = [RuleCheck(rule="environment.failed_before_tests", passed=before,
                        detail=(f"step {step!r} failed before any test ran" if before
                                else "tests ran in the failed step" if facts.tests_ran
                                else "no failed step found"))]
    match = None
    for line in facts.excerpt_lines:
        for pattern, label in INSTALL_PATTERNS:
            if pattern.search(line):
                match = (label, line)
                break
        if match is None and not facts.tests_ran and _MODULE_NOT_FOUND.search(line):
            match = ("ModuleNotFoundError while installing/setting up", line)
        if match:
            break
    checks.append(RuleCheck(rule="environment.setup_error_pattern", passed=match is not None,
                            detail=f"{match[0]}: {match[1].strip()[:160]}" if match
                            else "no install/setup error pattern in the excerpt"))
    return before or match is not None, checks


# A traceback frame: pytest's "path.py:123: in func" / "path.py:123: ValueError" (or "path.py:123 in func"),
# or Python's 'File "path.py", line 123'.
_FRAME = re.compile(r'^\s*(?:File "([^"]+\.py)", line \d+|([^\s"]+\.py):\d+(?::|\s+in\b))')
_SITE_PACKAGES = re.compile(r"[/\\](?:site|dist)-packages[/\\]([A-Za-z_][\w-]*)", re.IGNORECASE)
_STDLIB = re.compile(r"[/\\]lib[/\\]python\d+(?:\.\d+)?[/\\]([A-Za-z_][\w-]*)", re.IGNORECASE)
_TOOLCACHE = re.compile(r"hostedtoolcache[/\\]", re.IGNORECASE)
TEST_FRAMEWORKS = frozenset({"_pytest", "pytest", "pluggy", "unittest"})


def traceback_frames(text: str | None) -> list[str]:
    """File paths of the traceback's frames, outermost first (the last one raised)."""
    out = []
    for line in (text or "").splitlines():
        match = _FRAME.match(line)
        if match:
            out.append(match.group(1) or match.group(2))
    return out


def installed_location(path: str) -> tuple[bool, str | None, bool]:
    """(the path is in an installed package or a Python installation, the package or stdlib module name,
    it is the standard library)."""
    if match := _SITE_PACKAGES.search(path):
        return True, match.group(1), False
    if match := _STDLIB.search(path):
        return True, match.group(1), True
    return bool(_TOOLCACHE.search(path)), None, False


@dataclass
class Drift:
    """Dependency drift: the error was raised inside an installed package and no project code linked to the
    test changed since the last green run."""
    holds: bool
    check: RuleCheck
    package: str | None = None
    via: str | None = None  # the installed package that called it (the helper), if another one
    stdlib: bool = False  # raised inside Python's standard library


def dependency_drift(facts: SubjectFacts) -> Drift:
    """Environment (medium) for a failure inside an installed package when ALL hold: tests ran in the failed
    step; the innermost traceback frame is in site-packages / dist-packages / a Python installation, not a repo
    file (nor the test framework, nor this repository's own package installed there); no file changed since the
    last green run is linked to the test (the test file, a conftest.py, or a .py file in the traceback or its
    imports); a last green run exists and the test passed 3+ runs in a row up to it; no pass and fail on one
    commit."""
    rule = "environment.installed_package_error"

    def no(why: str) -> Drift:
        return Drift(False, RuleCheck(rule=rule, passed=False, detail=why))

    if facts.failed_before_tests is True or not facts.tests_ran:
        return no("the tests did not run in the failed step")
    frames = traceback_frames(facts.traceback_text)
    if not frames:
        return no("no traceback frame found for the test")
    installed, package, stdlib = installed_location(frames[-1])
    if not installed:
        return no(f"the error was raised in {frames[-1]}, not inside an installed package")
    if package is None:
        return no(f"the error was raised in {frames[-1]}, but the package could not be named")
    if package in TEST_FRAMEWORKS:
        return no(f"the error was raised by the test framework ({package}), not by a library the tests use")
    if package in _local_tops(known_repo_paths(facts))[0]:
        return no(f"the error was raised inside {package}, which is this repository's own code")
    via = None
    for path in reversed(frames[:-1]):  # the nearest installed package that called it
        found, name, _ = installed_location(path)
        if not found:
            break
        if name and name != package and name not in TEST_FRAMEWORKS:
            via = name
            break

    compare = facts.compare or {}
    green = compare.get("last_green_run")
    if green is None:
        return no(compare.get("message") or "no green run before this one")
    files = [f["filename"] for f in compare.get("files") or []]
    total = (compare.get("window") or {}).get("files_changed")
    if isinstance(total, int) and len(files) < total:
        return no(f"only {len(files)} of the {total} files changed since the last green run are known")
    for path in files:
        if path == facts.test_file:
            return no(f"the test file {path} changed since the last green run")
        if posixpath.basename(path) == "conftest.py":
            return no(f"{path} changed since the last green run (pytest loads it for the tests)")
        link = link_of(facts, path) if path.endswith(".py") else None
        if link:
            return no(f"{path} changed since the last green run and is {link}")
    if any(path.endswith(".py") for path in files) and (facts.imports is None or not facts.imports.complete):
        return no("Python files changed since the last green run and the test's imports could not all be read")
    stable, why = stable_before_window(facts.history, green)
    if not stable:
        return no(f"the test was not stable before the window: {why}")
    pairs = [p for p in (facts.history or {}).get("same_sha_pass_and_fail") or [] if p.get("comparable")]
    if pairs:
        return no(f"the test passed and failed on {pairs[0]['sha'][:7]}")
    where = f"Python's {package} module" if stdlib else package
    detail = (f"raised inside {where}" + (f" (called from {via})" if via else "")
              + "; no linked project code changed since the last green run")
    return Drift(True, RuleCheck(rule=rule, passed=True, detail=detail), package, via, stdlib)


def drift_recommendation(drift: Drift) -> str:
    what = "the Python version" if drift.stdlib else drift.package
    return f"Pin {what} to a version that worked" + (f", or upgrade the helper ({drift.via})" if drift.via else "") + "."


DEPENDENCY_FILE = re.compile(r"(?:^|/)(?:requirements[\w.-]*\.txt|pyproject\.toml|setup\.cfg|Pipfile|"
                             r"Pipfile\.lock|poetry\.lock|package\.json)$")
_SPECIFIER = r"(?:===|==|>=|<=|~=|!=|>|<)\s*[\w.*!+-]+"
_PIP_MISSING = re.compile(r"Could not find a version that satisfies the requirement\s+([A-Za-z0-9][A-Za-z0-9._-]*)"
                          rf"(?:\[[^\]]*\])?\s*({_SPECIFIER}(?:\s*,\s*{_SPECIFIER})*)?"
                          r"(?:\s*\(from versions:\s*([^)]*)\))?")
_FINAL_RELEASE = re.compile(r"^\d+(?:\.\d+)*$")


def _pip_missing(lines: list[str]) -> tuple[str, str | None, str | None, bool] | None:
    """(package, requested specifier, latest version listed, versions listed at all) from pip's error line."""
    for line in lines:
        match = _PIP_MISSING.search(line)
        if match:
            listed = [v.strip() for v in (match.group(3) or "").split(",") if v.strip() and v.strip() != "…"]
            listed = [] if listed == ["none"] else listed
            finals = [v for v in listed if _FINAL_RELEASE.match(v)]
            latest = (finals or listed or [None])[-1]
            requested = re.sub(r"\s+", "", match.group(2)) if match.group(2) else None
            return match.group(1), requested, latest, match.group(3) is not None
    return None


def setup_diagnosis(facts: SubjectFacts) -> tuple[SetupFix | None, list[RuleCheck]]:
    """What in the setup broke, using only values from the log and the diff: a dependency file that changed
    (with its added line and commit) and, for pip's "No matching distribution", the package, the requested
    version and the latest version listed in the same error line. A recommendation only: no automatic fix."""
    compare = facts.compare or {}
    fallback = compare.get("default_branch_comparison") or {}
    window = fallback if fallback else compare
    patches = {p["filename"]: p["patch"] for p in (facts.compare_untrusted or {}).get("patches") or []}
    messages = {m["sha"]: m["message"] for m in (facts.compare_untrusted or {}).get("commit_messages") or []}
    pip = _pip_missing(facts.excerpt_lines)
    package = pip[0] if pip else None

    changed = [f["filename"] for f in window.get("files") or [] if DEPENDENCY_FILE.search(f["filename"])]
    file = line = None
    for name in changed:
        added = [ln[1:].strip() for ln in patches.get(name, "").splitlines()
                 if ln.startswith("+") and not ln.startswith("+++") and ln[1:].strip()]
        mentioning = [ln for ln in added if package and re.search(rf"(?<![\w-]){re.escape(package)}(?![\w-])", ln,
                                                                   re.IGNORECASE)]
        if mentioning or (file is None and added):
            file, line = name, (mentioning or added)[0]
            if mentioning:
                break
    if file is None and changed:
        file = changed[0]
    commits = window.get("commits") or []
    commit = commits[0] if len(commits) == 1 else next(
        (c for c in commits if any(word and word.lower() in messages.get(c["sha"], "").lower()
                                   for word in (package, file and file.split("/")[-1]))), None)
    title = messages.get(commit["sha"], "").strip().splitlines()[0] if commit and messages.get(commit["sha"]) else None
    compared_with = fallback.get("label")
    where = f" ({compared_with})" if compared_with else (" since the last green run" if compare.get("last_green_run")
                                                         else "")
    checks = [RuleCheck(
        rule="environment.dependency_file_changed", passed=file is not None,
        detail=(f"{file} changed{where}" + (f": +{line}" if line else "")
                + (f" in {commit['sha'][:7]}" + (f" ({title})" if title else "") if commit else
                   f" in one of {len(commits)} commits" if commits else "")) if file
        else ("no dependency file changed" + where if window.get("files") is not None else
              "no comparison available (no green run, and the default branch could not be compared)"))]
    if pip:
        name, requested, latest, listed = pip
        available = (f"the latest available is {latest}" if latest
                     else f"no version of {name} is available" if listed else None)
        checks.append(RuleCheck(rule="environment.pip_version_not_found", passed=True,
                                detail=f"pip found no {name}{requested or ''}"
                                       + (f"; {available}" if available else "")))
    if not pip and file is None:
        return None, checks

    # Told directly, as an instruction: what to change, where, and to what (never "explain the problem").
    latest = f" (latest: {pip[2]})" if pip and pip[2] else ""
    none_exists = bool(pip and pip[3] and not pip[2])  # pip listed the versions, and there are none
    in_file = bool(pip and requested and file and line and package.lower() in line.lower())
    pinned = bool(pip and requested and requested.startswith("=="))
    if none_exists:
        text = f"Remove {package} from {file} or fix its name: no version of it exists." if in_file else \
            f"Remove the {package} requirement or fix its name: no version of it exists."
    elif in_file and pinned:
        text = f"Change the {package} pin in {file} to a version that exists{latest}."
    elif in_file:
        text = f"Change the {package} requirement in {file} ({package}{requested}) to one an existing version meets{latest}."
    elif pinned:
        text = f"Change the {package} pin ({package}{requested}) to a version that exists{latest}."
    elif pip:
        text = f"Change the {package} requirement to a version that exists{latest}."
    else:
        text = (f"Undo or correct the change to {file}" + (f" ({line})" if line else "")
                + (f" from {commit['sha'][:7]}" + (f" “{title}”" if title else "") if commit else "") + ".")
    fix = SetupFix(file=file, line=line, commit_sha=commit["sha"] if commit else None, commit_title=title,
                   compared_with=compared_with, package=package, requested=pip[1] if pip else None,
                   latest=pip[2] if pip else None, recommendation=text)
    return fix, checks


@dataclass
class FlakyFacts:
    same_sha: bool
    medium: bool
    failures: int | None  # commits where the test failed (None: no history)
    unexplained: int  # failures not explained by a change to the test file or a file it imports
    unknown: int  # failures that could not be checked
    checks: list[RuleCheck]


def linked_to_test(facts: SubjectFacts, path: str) -> bool:
    """The test file itself, or a file it imports (directly or through other repo modules)."""
    return path == facts.test_file or bool(facts.imports is not None and facts.imports.chain_to(path))


@dataclass
class Explanations:
    explained: list[tuple[str, str]]  # (failed sha, the linked file that changed functionally)
    unexplained: list[str]  # failed shas
    neutral: list[tuple[str, str, Change]]  # (failed sha, linked file, change) changes that don't explain it


def explain_failures(facts: SubjectFacts) -> Explanations:
    """Sort the history's failed commits. A failure is explained when the test file or a file it imports
    changed FUNCTIONALLY since the test last passed. A failure on a commit that also passed (comparable
    attempts) is never explained: the same code passed."""
    history = facts.history or {}
    same_sha = {p["sha"] for p in history.get("same_sha_pass_and_fail") or [] if p.get("comparable")}
    out = Explanations([], [], [])
    for entry in history.get("changes_before_failures") or []:
        files = entry.get("changed_py_files")
        if entry.get("sha") in same_sha:
            out.unexplained.append(entry["sha"])
            continue
        if files is None:
            continue  # not compared: unknown
        previous = (entry.get("previous_pass") or {}).get("sha")
        linked = [(f, facts.change(f, previous, entry["sha"])) for f in files if linked_to_test(facts, f)]
        hit = next((f for f, change in linked if is_functional(change)), None)
        if hit:
            out.explained.append((entry["sha"], hit))
        elif (facts.imports is not None and facts.imports.complete and entry.get("complete")
              and len(files) == entry.get("changed_py_files_total")):
            out.unexplained.append(entry["sha"])  # every changed file seen, none changed the test's code
            out.neutral += [(entry["sha"], f, change) for f, change in linked]
    return out


def flaky_checks(facts: SubjectFacts) -> FlakyFacts:
    history = facts.history
    if history is None:
        checks = [RuleCheck(rule="flaky.test_history", passed=False, detail="no test history available")]
        return FlakyFacts(False, False, None, 0, 0, checks)
    pairs = [p for p in history.get("same_sha_pass_and_fail") or [] if p.get("comparable")]
    per_commit = history.get("per_commit") or {}
    failed_commits = per_commit.get("commits_failed") or 0
    passed_commits = per_commit.get("commits_passed") or 0
    explanations = explain_failures(facts)
    explained, n = explanations.explained, len(explanations.unexplained)
    unknown = max(0, failed_commits - len(explained) - n)
    rate = n / (n + passed_commits) if n + passed_commits else None
    change = (history.get("test_file_change_in_window") or {}).get("changed")

    detail = f"{n} of {failed_commits} failures unexplained by code changes"
    if explained:
        detail += "; explained: " + ", ".join(f"{sha[:7]} ({path} changed since the test last passed)"
                                               for sha, path in explained[:2])
        if len(explained) > 2:
            detail += f" and {len(explained) - 2} more"
    if explanations.neutral:
        detail += "; " + ", ".join(f"at {sha[:7]} {path} changed ({change.note})"
                                   for sha, path, change in explanations.neutral[:2])
        if len(explanations.neutral) > 2:
            detail += f" and {len(explanations.neutral) - 2} more behaviour-neutral change(s)"
    if unknown:
        detail += f"; {unknown} could not be checked"
    checks = [
        RuleCheck(rule="flaky.same_sha_pass_and_fail", passed=bool(pairs),
                  detail=(f"passed and failed on {pairs[0]['sha'][:7]} "
                          f"({', '.join(pairs[0]['passed_attempts'] + pairs[0]['failed_attempts'])})"
                          if pairs else "never both passed and failed on one commit (comparable attempts)")),
        RuleCheck(rule="flaky.unexplained_failures_on_2_or_more_commits", passed=n >= 2, detail=detail),
        RuleCheck(rule="flaky.failure_rate_5_to_60_percent",
                  passed=rate is not None and FLAKY_RATE_MIN <= rate <= FLAKY_RATE_MAX,
                  detail=("no commit with a pass or an unexplained failure" if rate is None
                          else f"unexplained failures on {n} of {n + passed_commits} commits ({rate:.0%}); "
                               "explained failures are not counted")),
        RuleCheck(rule="flaky.test_file_unchanged", passed=change is False,
                  detail={False: "test file unchanged in the history window",
                          True: "test file changed in the history window"}.get(change, "unknown whether the test "
                                                                                       "file changed")),
    ]
    medium = all(c.passed for c in checks[1:])
    return FlakyFacts(bool(pairs), medium, failed_commits, n, unknown, checks)


def stable_before_window(history: dict | None, green: dict | None) -> tuple[bool, str]:
    """The test passed in >= STABLE_STREAK_MIN consecutive runs up to (and including) the last green run.
    A run counts only if no attempt of it failed the test and one passed it."""
    if green is None:
        return False, "no last green run to define the window"
    if history is None:
        return False, "no test history available"
    runs: dict[int, set[str]] = {}  # newest run first, as in the history
    for a in history.get("attempts") or []:
        runs.setdefault(a["run_id"], set()).add(a.get("outcome"))
    order = list(runs)
    if green["run_id"] not in runs:
        return False, f"the last green run {green['run_id']} is not in the test's history window"
    streak, stop = 0, None
    for run_id in order[order.index(green["run_id"]):]:
        outcomes = runs[run_id]
        if "failed" in outcomes or "passed" not in outcomes:
            stop = f"; before that it {'failed' if 'failed' in outcomes else 'did not run'} in run {run_id}"
            break
        streak += 1
    detail = (f"passed in {streak} consecutive run{'s' if streak != 1 else ''} up to the last green run "
              f"(at least {STABLE_STREAK_MIN} needed){stop or '; no failure before that in the history window'}")
    return streak >= STABLE_STREAK_MIN, detail


@dataclass
class RegressionFacts:
    suspect: str | None
    proposed: bool  # the AI named this file (else the rules found it, or nothing was found)
    green: bool
    in_diff: bool
    link: str | None  # how the suspect is linked to the test, in words
    stable: bool
    commit_in_window: bool
    checks: list[RuleCheck]

    @property
    def high(self) -> bool:
        return self.green and self.in_diff and self.link is not None and self.stable

    @property
    def medium(self) -> bool:
        return self.green and self.in_diff

    @property
    def qualifies(self) -> bool:
        """Fact-backed regression: what makes every flaky outcome impossible."""
        return self.green and self.in_diff and self.link is not None

    @property
    def confidence(self) -> str:
        return "high" if self.high else "medium"


def regression_checks(facts: SubjectFacts, suspect: str | None, *, proposed: bool,
                      commit_sha: str | None = None, check_commit: bool = False) -> RegressionFacts:
    compare = facts.compare or {}
    green = compare.get("last_green_run")
    changed = {f["filename"] for f in compare.get("files") or []}
    touched = green is not None and bool(suspect) and suspect in changed  # no green run: no green->red diff
    change = facts.window_change(suspect) if touched else None
    in_diff = touched and is_functional(change)  # a behaviour-neutral change is not evidence
    found = "" if proposed else " (found by the evidence rules)"
    how = f" ({change.note})" if change else ""
    checks = [
        RuleCheck(rule="regression.last_green_run_exists", passed=green is not None,
                  detail=f"last green run {green['run_id']} at {green['head_sha'][:7]}" if green
                  else compare.get("message") or "no green run before this one"),
        RuleCheck(rule="regression.suspected_file_in_green_to_red_diff", passed=in_diff,
                  detail=(f"{suspect}{found} changed between the last green run and this run{how}" if in_diff
                          else f"{suspect}{found} changed ({change.note}): no functional change since the last "
                               "green run" if touched
                          else f"{suspect} is not among the {len(changed)} changed files" if suspect
                          else "no suspected file proposed" if proposed
                          else "no file changed between the last green run and this run" if not changed
                          else f"none of the {len(changed)} changed files is linked to the test")),
    ]
    link = link_of(facts, suspect) if suspect else None
    unread = "" if facts.imports is not None else " (its imports are unknown: the test file could not be read)"
    checks.append(RuleCheck(
        rule="regression.file_in_traceback_or_imported_by_test", passed=link is not None,
        detail=(f"{suspect} is {link}" if link
                else f"{suspect} is neither in the traceback nor imported by {facts.test_file}{unread}" if suspect
                else f"no file changed since the last green run is in the traceback or imported by "
                     f"{facts.test_file}{unread}")))
    stable, stable_detail = stable_before_window(facts.history, green)
    checks.append(RuleCheck(rule="regression.stable_before_window", passed=stable, detail=stable_detail))

    sha = (commit_sha or "").lower()
    window_shas = [c["sha"] for c in compare.get("commits") or []]
    commit_in_window = bool(sha) and len(sha) >= 7 and any(s.startswith(sha) for s in window_shas)
    if check_commit:
        checks.append(RuleCheck(rule="regression.suspected_commit_in_window (info)", passed=commit_in_window,
                                detail=(f"{sha[:7]} is one of the {len(window_shas)} commits in the window"
                                        if commit_in_window else "no suspected commit proposed" if not sha
                                        else f"{sha[:7]} is not a commit between the last green run and this run")))
    return RegressionFacts(suspect, proposed, green is not None, in_diff, link, stable, commit_in_window, checks)


def evaluate_regression(facts: SubjectFacts, proposal: TestDiagnosis | None) -> tuple[RegressionFacts,
                                                                                       RegressionFacts | None]:
    """(the regression checks to show, the fact-backed regression that vetoes flaky, or None).

    The checks use the AI's suspected file when it proposed a regression with a file; otherwise the
    changed file the rules find linked to the test. If the AI's file does not qualify, another linked
    changed file still may: the guarantee holds whichever file the AI named."""
    is_regression = proposal is not None and proposal.proposed_classification == "regression"
    commit = {"commit_sha": proposal.suspected_commit_sha, "check_commit": True} if is_regression else {}
    if is_regression and proposal.suspected_file:
        shown = regression_checks(facts, proposal.suspected_file, proposed=True, **commit)
    else:
        found = linked_changes(facts)
        shown = regression_checks(facts, found[0] if found else None, proposed=False, **commit)
    if shown.qualifies:
        return shown, shown
    for path in linked_changes(facts):
        if path != shown.suspect:
            candidate = regression_checks(facts, path, proposed=False, **commit)
            if candidate.qualifies:  # a behaviour-neutral change never does
                return shown, candidate
    return shown, None


# ---------------------------------------------------------------- the decision

def decide(facts: SubjectFacts, proposal: TestDiagnosis | None, *, owner: str, repo: str,
           head_sha: str) -> Finding:
    subject = facts.subject
    is_env, checks = environment_checks(facts)
    p = proposal.proposed_classification if proposal else None
    flaky = flaky_checks(facts) if subject["kind"] == "test" else None
    if flaky:
        checks += flaky.checks
    drift = dependency_drift(facts) if subject["kind"] == "test" and not is_env else None
    if drift:
        checks.append(drift.check)
    regression = veto = None
    if subject["kind"] == "test" and not is_env:
        regression, veto = evaluate_regression(facts, proposal)

    def veto_reason() -> str:
        return (f"the test qualifies as a regression ({veto.confidence} confidence): {veto.suspect} changed since "
                f"the last green run and is {veto.link}, and a regression is never classified as flaky")

    adjusted, basis = None, None
    setup, setup_checks = setup_diagnosis(facts) if is_env else (None, [])
    checks += setup_checks
    if is_env:
        final, confidence = "environment", "high"
        if p not in (None, "environment"):
            adjusted = "the job failed in setup/install, before or outside the tests"
    elif flaky and flaky.same_sha and p in (None, "regression", "flaky"):
        if veto:
            final, confidence, basis = "regression", veto.confidence, veto
            if not (p == "regression" and veto.proposed):
                adjusted = veto_reason()
        else:
            final, confidence = "flaky", "high"
            if p == "regression":
                adjusted = "the test passed and failed on the same commit, which a code regression cannot explain"
    elif p is None:
        final, confidence = "insufficient_evidence", None
        adjusted = "there was no AI proposal for this test (" + ("; ".join(facts.notes) or "none given") + ")"
    elif p == "regression":
        if regression and regression.high:
            final, confidence, basis = "regression", "high", regression
        elif regression and regression.medium:
            final, confidence, basis = "regression", "medium", regression
        else:
            final, confidence = "insufficient_evidence", None
            failed = next((c for c in (regression.checks if regression else []) if not c.passed), None)
            adjusted = failed.detail if failed else "a regression could not be checked for this subject"
    elif p in ("flaky", "suspected_flaky"):
        possible = (flaky.unexplained + flaky.unknown) if flaky and flaky.failures is not None else None
        if veto:
            final, confidence, basis = "regression", veto.confidence, veto
            adjusted = veto_reason()
        elif p == "flaky" and flaky and flaky.medium:
            final, confidence = "flaky", "medium"
        elif possible == 1:
            final, confidence = "suspected_flaky", "low"
            if p == "flaky":
                adjusted = "only one failure is not explained by a code change, so flakiness is suspected, not shown"
        elif possible == 0:
            final, confidence = "insufficient_evidence", None
            adjusted = ("every failure in the history is explained by a functional change to the test file or a "
                        "file it imports" if flaky.failures else "the test history shows no failure of this test")
        elif p == "suspected_flaky" and flaky and (flaky.same_sha or flaky.medium):
            final, confidence = "suspected_flaky", "low"  # never raised to 'flaky'
        else:
            final, confidence = "insufficient_evidence", None
            adjusted = ("the history shows neither a pass and a fail on one commit nor an intermittent pattern of "
                        "failures unexplained by code changes with an unchanged test file")
    elif p == "environment":
        if drift and drift.holds:  # medium at most: the package's new behaviour is inferred, not shown
            final, confidence = "environment", "medium"
        else:
            final, confidence = "insufficient_evidence", None
            adjusted = "no setup/install failure was found" + (f", and {drift.check.detail}" if drift else "")
    else:
        final, confidence = "insufficient_evidence", None
    if regression is not None:  # the checks of the file that decided, else of the one evaluated
        checks += (basis or regression).checks

    finding = Finding(
        test_id=subject["id"], kind=subject["kind"], job_name=subject.get("job_name"),
        proposed_classification=p, classification=final, confidence=confidence,
        rule_checks=checks, recommended_action=RECOMMENDED_ACTIONS[final],
        explanation=proposal.explanation if proposal else "",
        alternatives_considered=proposal.alternatives_considered if proposal else [],
        adjusted_reason=f"Adjusted by evidence rules because {adjusted}." if adjusted else None,
        fetched_by_verifier=facts.fetched_by_verifier,
    )
    if basis is not None:
        _attach_suspects(finding, proposal, basis, owner=owner, repo=repo, head_sha=head_sha)
    if final == "environment":
        finding.setup_fix = setup
        if setup is not None:  # tell the user exactly what to change
            finding.recommended_action = setup.recommendation
        elif drift and drift.holds:
            finding.dependency_drift = DependencyDrift(package=drift.package, via=drift.via, stdlib=drift.stdlib,
                                                       recommendation=drift_recommendation(drift))
            finding.recommended_action = finding.dependency_drift.recommendation
    return finding


def _attach_suspects(finding: Finding, proposal: TestDiagnosis | None, basis: RegressionFacts, *,
                     owner: str, repo: str, head_sha: str) -> None:
    base = f"https://github.com/{quote(owner)}/{quote(repo)}"
    if proposal and basis.commit_in_window and proposal.suspected_commit_sha:
        sha = proposal.suspected_commit_sha.lower()
        finding.suspected_commit_sha = sha
        finding.suspected_commit_url = f"{base}/commit/{quote(sha)}"
    path = basis.suspect
    try:
        path = check_relative_path(path) if path else None
    except ValueError:
        path = None
    if path:
        finding.suspected_file = path
        url = f"{base}/blob/{quote(head_sha)}/{quote(path)}"
        lines = proposal.suspected_lines if proposal and basis.proposed else None  # the AI's lines, its file
        if lines and 0 < lines.start <= lines.end:
            finding.suspected_lines = LineRange(start=lines.start, end=lines.end)
            url += f"#L{lines.start}-L{lines.end}"
        finding.suspected_file_url = url


# ---------------------------------------------------------------- gathering the facts

Fetch = Callable[[str, dict], Awaitable[dict | None]]
_MISSING = object()


class _Cursor:
    """A position in the order a SEQUENTIAL run would make its requests: each step of one line of work takes
    the next number; work started by gather_ordered() nests under the step that started it."""

    def __init__(self, path: tuple = ()):
        self.path, self.step = path, 0

    def take(self) -> tuple:
        self.step += 1
        return self.path + (self.step,)


_CURSOR: ContextVar[_Cursor | None] = ContextVar("evidence_cursor", default=None)


def _cursor() -> _Cursor:
    cursor = _CURSOR.get()
    if cursor is None:
        cursor = _Cursor()
        _CURSOR.set(cursor)
    return cursor


async def gather_ordered(coros: list[Coroutine[Any, Any, Any]]) -> list:
    """Run independent fact lookups concurrently. Their requests still sort as if they ran one after another
    (the first coroutine's requests before the second's), so events and attributions don't depend on timing."""
    base = _cursor().take()

    async def one(index: int, coro: Coroutine) -> Any:
        _CURSOR.set(_Cursor(base + (index,)))  # this task's own copy of the context
        return await coro

    return list(await asyncio.gather(*(one(i, c) for i, c in enumerate(coros))))


class EvidenceSource:
    """Tool data for the gate: a result the agent already fetched, else a verifier fetch (cached). At most
    MAX_CONCURRENT_FETCHES fetches run at once; the same call requested twice (even concurrently) runs once."""

    def __init__(self, owner: str, repo: str, known: list[dict], fetch: Fetch,
                 max_concurrent: int = MAX_CONCURRENT_FETCHES):
        self.owner, self.repo = owner, repo
        self.known = known
        self.fetch = fetch
        self._fetched: dict[str, asyncio.Future] = {}  # this source's own fetches: a repeated read is free
        self._limit = asyncio.Semaphore(max_concurrent)
        # (position, key, tool, args) of every request that needed a fetch, in the order they were made
        self.requests: list[tuple[tuple, str, str, dict]] = []

    def _find(self, tool: str, match: dict) -> object:
        """The payload of a matching earlier result; None if that call found nothing (not_found, a
        permanent fact); _MISSING if it has to be fetched."""
        for result in reversed(self.known):
            if result["tool"] != tool:
                continue
            args = result["args"]
            if str(args.get("owner", "")).lower() != self.owner.lower() or \
               str(args.get("repo", "")).lower() != self.repo.lower():
                continue
            if not all(args.get(k) == v for k, v in match.items()):
                continue
            if result.get("ok"):
                return result["payload"]
            if ((result.get("payload") or {}).get("error") or {}).get("code") == "not_found":
                return None
        return _MISSING

    async def _run(self, tool: str, args: dict) -> dict | None:
        async with self._limit:
            return await self.fetch(tool, args)

    async def get(self, tool: str, match: dict, extra: dict | None = None) -> dict | None:
        payload = self._find(tool, match)
        if payload is not _MISSING:
            return payload
        args = {"owner": self.owner, "repo": self.repo,
                **{k: v for k, v in {**match, **(extra or {})}.items() if v is not None}}
        key = json.dumps([tool, args], sort_keys=True)
        self.requests.append((_cursor().take(), key, tool, args))
        if key not in self._fetched:
            self._fetched[key] = asyncio.ensure_future(self._run(tool, args))
        return await self._fetched[key]

    def attribute(self, facts: SubjectFacts, prefix: tuple = ()) -> None:
        """Record in ``facts`` the fetches its requests (those positioned under ``prefix``) caused, in the order
        a sequential run would have made them: a call that an earlier request (an earlier subject's, positioned
        before ``prefix``) already made is not a new fetch. Final as soon as this subject and every earlier one
        have finished, whatever later subjects still do."""
        n = len(prefix)
        done = {key for pos, key, _, _ in self.requests if pos[:n] != prefix and pos < prefix}
        for _, key, tool, args in sorted((r for r in self.requests if r[0][:n] == prefix), key=lambda r: r[0]):
            if key not in done:
                done.add(key)
                facts.fetched_by_verifier.append(tool)
                facts.verifier_calls.append((tool, args))


def fetch_key(tool: str, args: dict) -> str:
    """How the gate names one verifier fetch (the same key EvidenceSource uses)."""
    return json.dumps([tool, args], sort_keys=True)


def known_repo_paths(facts: SubjectFacts) -> set[str]:
    """Repository paths the facts mention: the test file, changed files, relative traceback paths."""
    paths = {facts.test_file}
    paths |= {f["filename"] for f in (facts.compare or {}).get("files") or []}
    for entry in (facts.history or {}).get("changes_before_failures") or []:
        paths |= set(entry.get("changed_py_files") or [])
    for path in _TRACEBACK_PATH.findall(facts.traceback_text or ""):
        try:
            paths.add(check_relative_path(path))
        except ValueError:
            pass
    return paths


async def read_whole_file(source: EvidenceSource, path: str, ref: str) -> tuple[str | None, str]:
    """(the file's text, "") or (None, why it can't be compared). Read through get_file_snippet, page by
    page (the first page is the same call the import graph makes); a cut or redacted line means the
    text is not exact, so the file is not compared."""
    lines: list[str] = []
    start = None
    while True:
        snippet = await source.get("get_file_snippet", {"path": path, "ref": ref, "symbol": None,
                                                        "start_line": start, "end_line": None})
        if snippet is None:
            return None, f"could not be read at {ref[:7]}"
        data = snippet.get("data") or {}
        code = (snippet.get("untrusted_content") or {}).get("code")
        total, end = data.get("total_lines") or 0, data.get("end_line") or 0
        if total > MAX_COMPARED_LINES:
            return None, f"too long to compare ({total} lines)"
        if code is None or snippet.get("truncated") or REDACTED in code:
            return None, f"not shown exactly at {ref[:7]} (cut or redacted lines)"
        lines += [_NUMBERED_LINE.sub("", line, count=1) for line in code.splitlines()]
        if end >= total:
            return "\n".join(lines) + "\n", ""
        start = end + 1


async def compare_versions(source: EvidenceSource, path: str, base: str, head: str,
                           status: str = "modified") -> Change:
    if status not in ("modified", "changed"):
        return Change(True, f"{status}: treated as functional")
    (before, why), (after, why_after) = await gather_ordered([read_whole_file(source, path, base),
                                                              read_whole_file(source, path, head)])
    if before is None or after is None:
        return Change(True, f"{why or why_after}: treated as functional")
    return classify_change(before, after)


def changes_to_compare(facts: SubjectFacts, proposal: TestDiagnosis | None) -> list[tuple[str, str, str, str]]:
    """(path, base sha, head sha, status) for every change a rule asks about: files linked to the test (or
    named by the AI) in the green->red diff, and linked files changed before each failure, newest first."""
    wanted: list[tuple[str, str, str, str]] = []
    compare = facts.compare or {}
    window = compare.get("window") or {}
    suspect = proposal.suspected_file if proposal else None
    if compare.get("last_green_run") and window.get("base_sha") and window.get("head_sha"):
        for f in compare.get("files") or []:
            path = f["filename"]
            if path.endswith(".py") and path != facts.test_file and (path == suspect or link_of(facts, path)):
                wanted.append((path, window["base_sha"], window["head_sha"], f.get("status") or "modified"))
    history = facts.history or {}
    same_sha = {p["sha"] for p in history.get("same_sha_pass_and_fail") or [] if p.get("comparable")}
    for entry in history.get("changes_before_failures") or []:
        previous = (entry.get("previous_pass") or {}).get("sha")
        if previous and entry.get("sha") not in same_sha:  # a same-sha failure is unexplained anyway
            wanted += [(path, previous, entry["sha"], "modified") for path in entry.get("changed_py_files") or []
                       if linked_to_test(facts, path)]
    seen: dict[tuple[str, str, str], tuple[str, str, str, str]] = {}
    for item in wanted:
        seen.setdefault(item[:3], item)
    return list(seen.values())[:MAX_COMPARED_CHANGES]  # the rest are treated as functional


async def gather_facts(subject: dict, job: dict | None, run: dict, proposal: TestDiagnosis | None,
                       source: EvidenceSource, run_id: int) -> SubjectFacts:
    """The same facts whatever the AI proposed: every flaky outcome needs the regression facts too.
    Independent fetches run concurrently; ``facts.verifier_calls`` lists the fetches in sequential order."""
    prefix = _cursor().take()
    token = _CURSOR.set(_Cursor(prefix))
    try:
        facts = await _gather_facts(subject, job, run, proposal, source, run_id)
    finally:
        _CURSOR.reset(token)
    source.attribute(facts, prefix)
    return facts


async def _in_place(prefix: tuple, work: Coroutine[Any, Any, SubjectFacts]) -> SubjectFacts:
    _CURSOR.set(_Cursor(prefix))  # a task runs in its own copy of the context
    return await work


class Gathering:
    """Every subject's facts gathered at once (they share one EvidenceSource, so a call two subjects need
    runs once). ``facts(i)`` waits for subject i and attributes its fetches as a sequential run would have:
    the findings and fetched_by_verifier don't depend on which subject finished first."""

    def __init__(self, items: list[tuple[dict, dict | None, TestDiagnosis | None]], run: dict,
                 source: EvidenceSource, run_id: int):
        self.source = source
        base = _cursor()
        self.prefixes = [base.take() for _ in items]
        self.tasks = [asyncio.ensure_future(_in_place(prefix, _gather_facts(subject, job, run, proposal, source,
                                                                           run_id)))
                      for prefix, (subject, job, proposal) in zip(self.prefixes, items)]

    async def facts(self, index: int) -> SubjectFacts:
        facts = await self.tasks[index]
        self.source.attribute(facts, self.prefixes[index])
        return facts

    def cancel(self) -> None:
        for task in self.tasks:
            task.cancel()


async def _gather_facts(subject: dict, job: dict | None, run: dict, proposal: TestDiagnosis | None,
                        source: EvidenceSource, run_id: int) -> SubjectFacts:
    facts = SubjectFacts(subject=subject)
    if job is not None:  # the ingest already read the failed step: no need to ask get_failed_run_summary
        facts.failed_before_tests, facts.tests_ran = job.get("failed_before_tests"), bool(job.get("tests_ran"))
    else:
        summary = await source.get("get_failed_run_summary", {"run_id": run_id})
        summary_job = next((j for j in ((summary or {}).get("data") or {}).get("failed_jobs") or []
                            if j.get("job_id") == subject.get("job_id")), None)
        if summary_job is not None:
            facts.failed_before_tests = summary_job.get("failed_before_tests")
            facts.tests_ran = bool(summary_job.get("tests_ran"))
    facts.excerpt_lines = (job or {}).get("excerpt_lines") or []
    if subject["kind"] != "test":
        if environment_checks(facts)[0]:  # a setup failure: what changed (a dependency file?) explains it
            compare = await source.get("compare_commits", {"run_id": run_id})
            facts.compare = (compare or {}).get("data")
            facts.compare_untrusted = (compare or {}).get("untrusted_content")
        return facts

    test_id = subject["id"]

    async def read(path: str) -> str | None:
        # the top of the file (where imports are), not a symbol or a line range the agent asked for
        snippet = await source.get("get_file_snippet", {"path": path, "ref": run["head_sha"], "symbol": None,
                                                        "start_line": None, "end_line": None})
        return ((snippet or {}).get("untrusted_content") or {}).get("code")

    # The test file is read together with the rest: the import graph starts there, and reading it needs
    # nothing the other three return (the graph waits for them only to know which paths are in the repo).
    history, compare, excerpt, _test_file = await gather_ordered([
        source.get("get_test_history", {"run_id": run_id, "test_id": test_id}),
        source.get("compare_commits", {"run_id": run_id}),
        source.get("get_log_excerpt", {"job_id": subject["job_id"], "test_id": test_id}),
        read(facts.test_file),
    ])
    facts.history = (history or {}).get("data")
    facts.compare = (compare or {}).get("data")
    facts.compare_untrusted = (compare or {}).get("untrusted_content")
    facts.traceback_text = ((excerpt or {}).get("untrusted_content") or {}).get("log_excerpt")

    facts.imports = await build_import_graph(facts.test_file, read, known_repo_paths(facts))
    wanted = changes_to_compare(facts, proposal)
    compared = await gather_ordered([compare_versions(source, path, base, head, status)
                                     for path, base, head, status in wanted])
    for (path, base, head, _status), change in zip(wanted, compared):
        facts.changes[(path, base, head)] = change
    return facts
