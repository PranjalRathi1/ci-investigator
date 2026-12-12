"""Constrained fixes: apply the LLM's search/replace edits to the REAL file text, compute the diff ourselves
(difflib), and check every fix rule in code. Pure functions, no I/O.

Fix rules (CLAUDE.md): one logical bug; at most 2 source files and 40 lines added + deleted; never test
files or .github/workflows; no new or deleted files; every old_snippet found exactly once; the patched file
parses with ast; the signatures of the functions the patch touches do not change.
"""

import ast
import difflib
import hashlib
import posixpath
from dataclasses import dataclass, field

from app.mcp_server.schemas import check_relative_path

MAX_FIX_FILES = 2
MAX_FIX_LINES = 40


def is_test_file(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    return (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
            or any(part in ("tests", "test") for part in parts[:-1]))


def is_workflow_file(path: str) -> bool:
    return path.startswith(".github/workflows/")


def unified_diff(path: str, before: str, after: str) -> str:
    lines = difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                 fromfile=f"a/{path}", tofile=f"b/{path}")
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)


def lines_changed(diff: str) -> int:
    """Added + deleted lines of a unified diff (headers not counted)."""
    return sum(1 for line in diff.splitlines()
               if (line.startswith("+") and not line.startswith("+++"))
               or (line.startswith("-") and not line.startswith("---")))


def action_id_for(kind: str, key: str) -> str:
    """The id of an action: a hash of its exact payload (kind + diff, or kind + run id + attempt)."""
    return hashlib.sha256(f"{kind}\n{key}".encode()).hexdigest()[:20]


# ---------------------------------------------------------------- signatures

def _signatures(tree: ast.Module) -> dict[str, tuple[str, int, int]]:
    """Qualified function name -> (signature dump, first line, last line), methods as Class.method."""
    out: dict[str, tuple[str, int, int]] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}{child.name}"
                signature = "|".join([type(child).__name__, ast.dump(child.args),
                                      ast.dump(child.returns) if child.returns else "",
                                      *(ast.dump(d) for d in child.decorator_list)])
                start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                out.setdefault(name, (signature, start, child.end_lineno or child.lineno))
                visit(child, f"{name}.")
            elif isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")
            else:
                visit(child, prefix)

    visit(tree, "")
    return out


def _changed_lines(before: list[str], after: list[str]) -> tuple[set[int], set[int]]:
    """1-based line numbers the change touches in the old and in the new text (an insertion touches the
    lines around it)."""
    old, new = set(), set()
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        old |= set(range(i1 + 1, i2 + 1)) if i2 > i1 else {i1, i1 + 1}
        new |= set(range(j1 + 1, j2 + 1)) if j2 > j1 else {j1, j1 + 1}
    return old, new


def signature_changes(before: str, after: str) -> list[str]:
    """Functions the change touches whose signature differs (or that appear or disappear)."""
    old_funcs, new_funcs = _signatures(ast.parse(before)), _signatures(ast.parse(after))
    old_lines, new_lines = _changed_lines(before.splitlines(), after.splitlines())
    touched = {name for name, (_, a, b) in old_funcs.items() if old_lines & set(range(a, b + 1))}
    touched |= {name for name, (_, a, b) in new_funcs.items() if new_lines & set(range(a, b + 1))}
    problems = []
    for name in sorted(touched):
        if name not in new_funcs:
            problems.append(f"{name} was removed or renamed")
        elif name not in old_funcs:
            problems.append(f"{name} is new")
        elif old_funcs[name][0] != new_funcs[name][0]:
            problems.append(f"the signature of {name} changed")
    return problems


# ---------------------------------------------------------------- validation

@dataclass
class FixValidation:
    checks: list[dict] = field(default_factory=list)  # {check, passed, detail}
    patched: dict[str, str] = field(default_factory=dict)  # path -> new text
    diff: str = ""
    files: list[str] = field(default_factory=list)
    lines_changed: int = 0

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c["passed"] for c in self.checks)

    @property
    def errors(self) -> list[str]:
        return [f"{c['check']}: {c['detail']}" for c in self.checks if not c["passed"]]

    def check(self, name: str, passed: bool, detail: str) -> None:
        self.checks.append({"check": name, "passed": passed, "detail": detail})


def apply_edits(originals: dict[str, str], edits: list[dict]) -> tuple[dict[str, str], list[str]]:
    """Apply the edits in order, each to its file as it stands by then. (new texts, problems)."""
    texts = dict(originals)
    problems = []
    for edit in edits:
        path, old, new = edit["path"], edit["old_snippet"], edit["new_snippet"]
        text = texts.get(path)
        if text is None:
            continue  # reported by the "no new or deleted files" check
        count = text.count(old) if old else 0
        if count != 1:
            problems.append(f"{path}: the old snippet was found {count} times" + ("" if old else " (it is empty)"))
            continue
        texts[path] = text.replace(old, new, 1)
    return texts, problems


def validate_fix(edits: list[dict], originals: dict[str, str | None]) -> FixValidation:
    """Every fix rule, checked on the edits applied to ``originals`` (path -> current text, None if the
    file does not exist at the target)."""
    v = FixValidation()
    paths = list(dict.fromkeys(edit["path"] for edit in edits))
    v.files = paths
    bad_paths = []
    for path in paths:
        try:
            check_relative_path(path)
        except ValueError:
            bad_paths.append(path)
    v.check("edits.present", bool(edits) and not bad_paths,
            f"{len(edits)} edit(s) in {len(paths)} file(s)" if edits and not bad_paths
            else f"not a repository path: {', '.join(bad_paths)}" if bad_paths else "no edits")
    tests = [p for p in paths if is_test_file(p)]
    v.check("scope.no_test_files", not tests, f"edits test files: {', '.join(tests)}" if tests else "no test file edited")
    workflows = [p for p in paths if is_workflow_file(p)]
    v.check("scope.no_workflow_files", not workflows,
            f"edits workflow files: {', '.join(workflows)}" if workflows else "no workflow file edited")
    v.check("scope.max_2_source_files", len(paths) <= MAX_FIX_FILES,
            f"{len(paths)} file(s) (at most {MAX_FIX_FILES})")
    missing = [p for p in paths if originals.get(p) is None]

    present = {p: originals[p] for p in paths if originals.get(p) is not None}
    patched, problems = apply_edits(present, [e for e in edits if e["path"] in present])
    emptied = [p for p in present if not patched[p].strip()]
    v.check("scope.no_new_or_deleted_files", not missing and not emptied,
            f"not in the repository at the target: {', '.join(missing)}" if missing
            else f"would empty: {', '.join(emptied)}" if emptied else "only existing files are modified")
    v.check("edits.old_snippet_found_once", not problems,
            "; ".join(problems) if problems else "every old snippet appears exactly once")
    if problems or missing or not edits:
        reason = "not checked: the edits do not apply"
        for name in ("scope.max_40_lines", "syntax.parses", "signatures.unchanged"):
            v.check(name, False, reason)
        return v

    v.patched = {p: patched[p] for p in paths if patched[p] != present[p]}
    v.diff = "".join(unified_diff(p, present[p], v.patched[p]) for p in paths if p in v.patched)
    v.lines_changed = lines_changed(v.diff)
    v.check("scope.max_40_lines", 0 < v.lines_changed <= MAX_FIX_LINES,
            f"{v.lines_changed} line(s) added + deleted (at most {MAX_FIX_LINES})" if v.lines_changed
            else "the edits change nothing")
    syntax, signatures = [], []
    for path, text in v.patched.items():
        if not path.endswith(".py"):
            syntax.append(f"{path} is not a Python file")
            continue
        try:
            ast.parse(text)
        except SyntaxError as exc:
            syntax.append(f"{path} line {exc.lineno}: {exc.msg}")
            continue
        signatures += [f"{posixpath.basename(path)}: {p}" for p in signature_changes(present[path], text)]
    v.check("syntax.parses", not syntax, "; ".join(syntax) if syntax else "the patched file(s) parse with ast")
    v.check("signatures.unchanged", not signatures and not syntax,
            "; ".join(signatures) if signatures else "not checked: a file does not parse" if syntax
            else "the touched functions keep their signatures")
    return v
