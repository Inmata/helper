"""Find likely hard-coded human-facing prose without running plugins."""

import ast
from collections import Counter
import hashlib
import json
import re
import tokenize
from dataclasses import dataclass

SINKS = frozenset({"reply", "reply_at", "send_text", "send_at_text"})
TEXT_KW = ("text", "content", "body")
SOURCE_ROOTS = ("plugins", "wxbot_framework", "native")
DYNAMIC = "\0"
UNKNOWN = (DYNAMIC,)
MAX_VARIANTS = 24
SINK_TOKEN = DYNAMIC + "send:"
HUMAN_WORDS = re.compile(r"[\u3400-\u9fff]{2,}|\b[A-Za-z]{2,}\b")
COMMAND = re.compile(r"/[\w-]+(?:\s.*)?$")
STRUCTURAL = re.compile(r"@\S{0,64}\u2005$")


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    sink: str
    text: str
    scope: str
    fingerprint: str


def words(candidate):
    """A bare command/mention or wire punctuation is data, not a natural-language wrapper."""
    for line in candidate.splitlines():
        line = line.strip()
        if not line or COMMAND.fullmatch(line) or STRUCTURAL.fullmatch(line):
            continue
        # Python format placeholders are runtime values, not hard-coded words.
        line = re.sub(r"\{[^{}]*\}", " ", line)
        if HUMAN_WORDS.search(line):
            return line.replace(DYNAMIC, "{…}")
    return ""


def variants(values):
    return tuple(dict.fromkeys(values))[:MAX_VARIANTS] or UNKNOWN


def concat(left, right):
    return variants(a + b for a in left for b in right)


class Scope:
    def __init__(self, parent=None):
        self.parent = parent
        self.values = {}
        self.functions = {}

    def find(self, field, name, default):
        scope = self
        while scope is not None:
            group = getattr(scope, field)
            if name in group:
                return group[name]
            scope = scope.parent
        return default

    def fork(self):
        other = Scope(self.parent)
        other.values.update(self.values)
        other.functions.update(self.functions)
        return other


class Scanner:
    def __init__(self, path):
        self.path = path
        self.findings = {}
        self.active = set()
        self.scopes = {}

    def index_scope(self, node, names=()):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names = (*names, node.name)
        self.scopes[node] = ".".join(names)
        for child in ast.iter_child_nodes(node):
            self.index_scope(child, names)

    def report(self, node, method, value):
        scope = self.scopes[node]
        call = ast.dump(node, include_attributes=False)
        for candidate in value:
            found = words(candidate)
            if found:
                proof = json.dumps([self.path, scope, method, call, candidate], ensure_ascii=False)
                fingerprint = hashlib.sha256(proof.encode("utf-8")).hexdigest()
                site = (node.lineno, node.col_offset, fingerprint)
                self.findings.setdefault(site, Finding(self.path, node.lineno, method, found, scope, fingerprint))

    def expr(self, node, scope):
        if node is None:
            return UNKNOWN
        if isinstance(node, ast.Constant):
            return (node.value,) if isinstance(node.value, str) else UNKNOWN
        if isinstance(node, ast.Name):
            return scope.find("values", node.id, UNKNOWN)
        if isinstance(node, ast.Attribute) and node.attr in SINKS:
            return (SINK_TOKEN + node.attr,)
        if isinstance(node, ast.JoinedStr):
            parts = ("",)
            for item in node.values:
                values = self.expr(item.value if isinstance(item, ast.FormattedValue) else item, scope)
                parts = concat(parts, values)
            return parts
        if isinstance(node, ast.BinOp):
            left, right = self.expr(node.left, scope), self.expr(node.right, scope)
            if isinstance(node.op, ast.Add):
                return concat(left, right)
            if isinstance(node.op, ast.Mod):
                return left
            return UNKNOWN
        if isinstance(node, (ast.List, ast.Set, ast.Tuple, ast.BoolOp)):
            return variants(text for value in (node.values if isinstance(node, ast.BoolOp) else node.elts)
                            for text in self.expr(value, scope))
        if isinstance(node, ast.IfExp):
            self.expr(node.test, scope)
            return variants((*self.expr(node.body, scope), *self.expr(node.orelse, scope)))
        if isinstance(node, ast.Call):
            args = [self.expr(item, scope) for item in node.args]
            kwargs = {item.arg: self.expr(item.value, scope) for item in node.keywords}
            target = node.func
            name = target.id if isinstance(target, ast.Name) else getattr(target, "attr", "")
            sinks = (name,) if isinstance(target, ast.Attribute) and name in SINKS else tuple(
                token.removeprefix(SINK_TOKEN) for token in self.expr(target, scope) if token.startswith(SINK_TOKEN))
            for sink in sinks:
                text = args[1] if len(args) >= 2 else next((kwargs[k] for k in TEXT_KW if k in kwargs), UNKNOWN)
                self.report(node, sink, text)
            fn = scope.find("functions", name, None) if isinstance(target, ast.Name) or (
                isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                and target.value.id in ("self", "cls")) else None
            if fn is not None:
                # Attribute methods receive the instance implicitly.
                return self.call(*fn, args if isinstance(target, ast.Name) else [UNKNOWN, *args], kwargs)
            if name == "str" and args:
                return args[0]
            if isinstance(target, ast.Attribute):
                receiver = self.expr(target.value, scope)
                if name in {"format", "strip", "lstrip", "rstrip", "removeprefix", "removesuffix", "replace"}:
                    return receiver
                if name == "join" and args:
                    return variants((*receiver, *args[0]))
            return UNKNOWN
        for child in ast.iter_child_nodes(node):
            self.expr(child, scope)
        return UNKNOWN

    def call(self, node, parent, args, kwargs):
        if node in self.active:
            return UNKNOWN
        self.active.add(node)
        try:
            scope = Scope(parent)
            all_args = node.args.posonlyargs + node.args.args
            defaults = [UNKNOWN] * (len(all_args) - len(node.args.defaults)) + [
                self.expr(value, parent) for value in node.args.defaults]
            for i, arg in enumerate(all_args):
                scope.values[arg.arg] = args[i] if len(args) > i else kwargs.get(arg.arg, defaults[i])
            for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                scope.values[arg.arg] = kwargs.get(arg.arg, self.expr(default, parent))
            returns = self.block(node.body, scope)
            return variants(returns)
        finally:
            self.active.remove(node)

    def block(self, statements, scope):
        returns = []
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope.functions[node.name] = node, scope
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(node, ast.ClassDef):
                self.block(node.body, Scope(scope))
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                content = self.expr(node.value, scope)
                for target in node.targets if isinstance(node, ast.Assign) else (node.target,):
                    if isinstance(target, ast.Name):
                        scope.values[target.id] = concat(self.expr(target, scope), content) if (
                            isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add)) else content
            elif isinstance(node, ast.Return):
                returns.extend(self.expr(node.value, scope))
            elif isinstance(node, ast.If):
                self.expr(node.test, scope)
                yes, no = scope.fork(), scope.fork()
                returns.extend(self.block(node.body, yes))
                returns.extend(self.block(node.orelse, no))
                for key in yes.values.keys() | no.values.keys():
                    scope.values[key] = variants((*yes.find("values", key, UNKNOWN), *no.find("values", key, UNKNOWN)))
            else:
                # Look inside with/try/loops/handlers without pretending to solve control flow.
                for part in ast.iter_child_nodes(node):
                    if isinstance(part, ast.stmt):
                        returns.extend(self.block((part,), scope))
                    elif isinstance(part, (ast.ExceptHandler, ast.match_case)):
                        returns.extend(self.block(part.body, scope.fork()))
                    else:
                        self.expr(part, scope)
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.call(node, scope, [], {})
        return returns

    def scan(self, text):
        module = ast.parse(text, filename=self.path)
        self.index_scope(module)
        self.block(module.body, Scope())
        return sorted(self.findings.values(), key=lambda hit: (hit.line, hit.fingerprint))


def scan_tree(root, *, keep_exceptions=False):
    """Repeat the exact-case exemption ledger, never skip a file, directory or module."""
    exception_file = root / "tools" / "reply_voice_exceptions.json"
    approved = Counter()
    if not keep_exceptions and exception_file.is_file():
        entries = json.loads(exception_file.read_text(encoding="utf-8"))
        for entry in entries:
            if entry["count"] < 1 or not entry["reason"]:
                raise ValueError("invalid reply voice exception")
            approved[entry["fingerprint"]] += entry["count"]
    findings = []
    for name in SOURCE_ROOTS:
        for source in sorted((root / name).rglob("*.py")):
            relative = source.relative_to(root).as_posix()
            if "__pycache__" in source.parts or source.is_symlink():
                continue
            with tokenize.open(source) as handle:
                for hit in Scanner(relative).scan(handle.read()):
                    if approved[hit.fingerprint]:
                        approved[hit.fingerprint] -= 1
                    else:
                        findings.append(hit)
    return findings
