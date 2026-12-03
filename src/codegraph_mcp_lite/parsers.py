"""Zero-dependency structural parsers for Python (AST) and TypeScript/JavaScript/Go (lexical brace-scope)."""

from __future__ import annotations

import ast
import posixpath
import re
from pathlib import Path

from .models import RawReference, SymbolNode

LANGUAGE_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".mjs": "javascript",
    ".jsx": "javascript",
    ".go": "go",
}

HTTP_METHODS = {"get", "post", "put", "delete", "patch"}

PYTHON_BUILTINS_IGNORE = {
    "abs", "all", "any", "bool", "bytes", "callable", "chr", "classmethod",
    "dict", "dir", "divmod", "enumerate", "Exception", "filter", "float",
    "format", "frozenset", "getattr", "hasattr", "hash", "hex", "id", "int",
    "isinstance", "issubclass", "iter", "len", "list", "map", "max", "min",
    "next", "object", "open", "ord", "pow", "print", "property", "range",
    "repr", "reversed", "round", "RuntimeError", "set", "setattr", "slice",
    "sorted", "staticmethod", "str", "sum", "super", "tuple", "type",
    "ValueError", "TypeError", "KeyError", "vars", "zip",
}

POLYGLOT_KEYWORDS_IGNORE = {
    "if", "else", "for", "while", "switch", "case", "catch", "return",
    "throw", "typeof", "instanceof", "new", "await", "async", "function",
    "super", "import", "export", "require", "Promise", "Array", "Object",
    "String", "Number", "Boolean", "Error", "Map", "Set", "Math", "JSON",
    "Date", "RegExp", "parseInt", "parseFloat", "setTimeout", "clearTimeout",
    "make", "len", "cap", "append", "copy", "delete", "panic", "recover",
}


def detect_language(path: Path) -> str | None:
    return LANGUAGE_BY_SUFFIX.get(path.suffix.lower())


def _compact_doc(raw: str | None) -> str:
    if not raw:
        return ""
    first_line = next((ln.strip() for ln in raw.strip().splitlines() if ln.strip()), "")
    return first_line[:160]


def _resolve_relative_import(file_path: str, module: str | None, level: int) -> str:
    parts = [p for p in posixpath.dirname(file_path).split("/") if p and p != "."]
    if parts and parts[0] == "src":
        parts = parts[1:]
    up = max(0, level - 1)
    base_parts = parts[: max(0, len(parts) - up)] if up > 0 else parts
    if module:
        base_parts.extend(module.split("."))
    return ".".join(base_parts)


def _format_py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    try:
        args_str = ast.unparse(node.args)
    except Exception:
        args_str = "..."
    ret_str = ""
    if node.returns is not None:
        try:
            ret_str = f" -> {ast.unparse(node.returns)}"
        except Exception:
            ret_str = ""
    return f"{prefix} {node.name}({args_str}){ret_str}"


def _extract_route_decorator(decorators: list[ast.expr]) -> str:
    for dec in decorators:
        if not isinstance(dec, ast.Call):
            continue
        func = dec.func
        method = ""
        if isinstance(func, ast.Attribute):
            attr_lower = func.attr.lower()
            if attr_lower in HTTP_METHODS:
                method = attr_lower.upper()
            elif attr_lower == "route":
                method = "ROUTE"
                for kw in dec.keywords:
                    if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                        methods = [
                            elt.value.upper()
                            for elt in kw.value.elts
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                        ]
                        if methods:
                            method = "/".join(methods)
        if method and dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
            path_val = dec.args[0].value
            return f"{method} {path_val}"
    return ""


def _annotation_type_name(ann: ast.expr | None) -> str:
    if ann is None:
        return ""
    if isinstance(ann, ast.Name):
        return ann.id
    if isinstance(ann, ast.Attribute):
        return ann.attr
    if isinstance(ann, ast.Subscript):
        return _annotation_type_name(ann.value)
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        return _annotation_type_name(ann.left) or _annotation_type_name(ann.right)
    return ""


class _PythonFileExtractor(ast.NodeVisitor):
    def __init__(self, file_path: str, source: str) -> None:
        self.file_path = file_path
        self.lines = source.splitlines()
        self.symbols: list[SymbolNode] = []
        self.refs: list[RawReference] = []

        self.module_id = f"{file_path}::<module>"
        self.scope_stack: list[tuple[str, str]] = []  # (name, kind)
        self.import_aliases: dict[str, str] = {}  # local_alias -> dotted target
        self.module_aliases: dict[str, str] = {}  # local_alias -> dotted module
        self.class_attr_types: dict[tuple[str, str], str] = {}  # (ClassName, attr) -> TypeName
        self.local_var_types: list[dict[str, str]] = [{}]
        self._in_decorator = False

    def current_symbol_id(self) -> str:
        if not self.scope_stack:
            return self.module_id
        qual = ".".join(name for name, _ in self.scope_stack)
        return f"{self.file_path}::{qual}"

    def current_class(self) -> str | None:
        for name, kind in reversed(self.scope_stack):
            if kind == "class":
                return name
        return None

    def extract(self, tree: ast.Module) -> tuple[list[SymbolNode], list[RawReference]]:
        total_lines = max(1, len(self.lines))
        self.symbols.append(
            SymbolNode(
                symbol_id=self.module_id,
                name=posixpath.basename(self.file_path),
                qualified_name="<module>",
                kind="module",
                language="python",
                file_path=self.file_path,
                start_line=1,
                end_line=total_lines,
                signature=f"module {self.file_path}",
                docstring=_compact_doc(ast.get_docstring(tree)),
            )
        )
        self._precollect_class_attrs(tree)
        self.visit(tree)
        return self.symbols, self.refs

    def _precollect_class_attrs(self, tree: ast.Module) -> None:
        """Scan class __init__ and class annotations so `self.service.run()` resolves accurately."""
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            cls_name = node.name
            for body_item in node.body:
                if isinstance(body_item, ast.AnnAssign) and isinstance(body_item.target, ast.Name):
                    tname = _annotation_type_name(body_item.annotation)
                    if tname:
                        self.class_attr_types[(cls_name, body_item.target.id)] = tname
                elif isinstance(body_item, (ast.FunctionDef, ast.AsyncFunctionDef)) and body_item.name == "__init__":
                    param_types: dict[str, str] = {}
                    for arg in body_item.args.args + body_item.args.kwonlyargs:
                        tname = _annotation_type_name(arg.annotation)
                        if tname:
                            param_types[arg.arg] = tname
                    for sub in ast.walk(body_item):
                        if isinstance(sub, ast.Assign):
                            rhs_type = self._infer_expr_type(sub.value, param_types)
                            if rhs_type:
                                for tgt in sub.targets:
                                    if (
                                        isinstance(tgt, ast.Attribute)
                                        and isinstance(tgt.value, ast.Name)
                                        and tgt.value.id == "self"
                                    ):
                                        self.class_attr_types[(cls_name, tgt.attr)] = rhs_type
                        elif isinstance(sub, ast.AnnAssign):
                            if (
                                isinstance(sub.target, ast.Attribute)
                                and isinstance(sub.target.value, ast.Name)
                                and sub.target.value.id == "self"
                            ):
                                tname = _annotation_type_name(sub.annotation) or self._infer_expr_type(
                                    sub.value, param_types
                                )
                                if tname:
                                    self.class_attr_types[(cls_name, sub.target.attr)] = tname

    def _infer_expr_type(self, expr: ast.expr | None, var_types: dict[str, str]) -> str:
        if expr is None:
            return ""
        if isinstance(expr, ast.Name):
            return var_types.get(expr.id, "")
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Name):
                fname = expr.func.id
                if fname[:1].isupper():
                    return fname
            elif isinstance(expr.func, ast.Attribute) and expr.func.attr[:1].isupper():
                return expr.func.attr
        return ""

    def visit_Import(self, node: ast.Import) -> None:
        src_id = self.current_symbol_id()
        for alias in node.names:
            as_name = alias.asname or alias.name.split(".")[0]
            self.module_aliases[as_name] = alias.name
            self.refs.append(
                RawReference(
                    file_path=self.file_path,
                    source_id=src_id,
                    line=node.lineno,
                    ref_kind="IMPORTS",
                    target_expr=alias.name,
                )
            )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        src_id = self.current_symbol_id()
        mod_path = (
            _resolve_relative_import(self.file_path, node.module, node.level)
            if node.level > 0
            else (node.module or "")
        )
        if mod_path:
            self.refs.append(
                RawReference(
                    file_path=self.file_path,
                    source_id=src_id,
                    line=node.lineno,
                    ref_kind="IMPORTS",
                    target_expr=mod_path,
                )
            )
        for alias in node.names:
            if alias.name == "*":
                continue
            local_name = alias.asname or alias.name
            qualified = f"{mod_path}::{alias.name}" if mod_path else alias.name
            self.import_aliases[local_name] = qualified

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qual_parts = [n for n, _ in self.scope_stack] + [node.name]
        qual_name = ".".join(qual_parts)
        sym_id = f"{self.file_path}::{qual_name}"

        bases_rendered: list[str] = []
        for base in node.bases:
            try:
                b_str = ast.unparse(base)
            except Exception:
                b_str = ""
            if b_str:
                bases_rendered.append(b_str)
                base_short = b_str.split("[")[0].strip()
                hint = self.import_aliases.get(base_short, "")
                self.refs.append(
                    RawReference(
                        file_path=self.file_path,
                        source_id=sym_id,
                        line=node.lineno,
                        ref_kind="INHERITS",
                        target_expr=base_short,
                        hint_type=f"import:{hint}" if hint else "",
                    )
                )

        sig = f"class {node.name}({', '.join(bases_rendered)})" if bases_rendered else f"class {node.name}"
        self.symbols.append(
            SymbolNode(
                symbol_id=sym_id,
                name=node.name,
                qualified_name=qual_name,
                kind="class",
                language="python",
                file_path=self.file_path,
                start_line=node.lineno,
                end_line=getattr(node, "end_lineno", node.lineno),
                signature=sig,
                docstring=_compact_doc(ast.get_docstring(node)),
            )
        )

        self.scope_stack.append((node.name, "class"))
        self.local_var_types.append({})
        for child in node.body:
            self.visit(child)
        self.local_var_types.pop()
        self.scope_stack.pop()

    def _visit_callable(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        enclosing_class = self.current_class()
        kind = "method" if enclosing_class and self.scope_stack[-1][1] == "class" else "function"
        qual_parts = [n for n, _ in self.scope_stack] + [node.name]
        qual_name = ".".join(qual_parts)
        sym_id = f"{self.file_path}::{qual_name}"
        route_meta = _extract_route_decorator(node.decorator_list)

        self.symbols.append(
            SymbolNode(
                symbol_id=sym_id,
                name=node.name,
                qualified_name=qual_name,
                kind=kind,
                language="python",
                file_path=self.file_path,
                start_line=node.lineno,
                end_line=getattr(node, "end_lineno", node.lineno),
                signature=_format_py_signature(node),
                docstring=_compact_doc(ast.get_docstring(node)),
                route_meta=route_meta,
            )
        )

        fn_vars: dict[str, str] = {}
        for arg in node.args.args + node.args.kwonlyargs:
            tname = _annotation_type_name(arg.annotation)
            if tname:
                fn_vars[arg.arg] = tname

        self._in_decorator = True
        for dec in node.decorator_list:
            self.visit(dec)
        self._in_decorator = False

        self.scope_stack.append((node.name, kind))
        self.local_var_types.append(fn_vars)
        for stmt in node.body:
            self.visit(stmt)
        self.local_var_types.pop()
        self.scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_callable(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_callable(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        cur_vars = self.local_var_types[-1]
        inferred = self._infer_expr_type(node.value, cur_vars)
        if inferred:
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    cur_vars[tgt.id] = inferred
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        cur_vars = self.local_var_types[-1]
        if isinstance(node.target, ast.Name):
            tname = _annotation_type_name(node.annotation) or self._infer_expr_type(node.value, cur_vars)
            if tname:
                cur_vars[node.target.id] = tname
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        src_id = self.current_symbol_id()
        cls_name = self.current_class()
        cur_vars = self.local_var_types[-1]

        func = node.func
        if isinstance(func, ast.Name):
            fname = func.id
            if fname not in PYTHON_BUILTINS_IGNORE:
                hint = ""
                if fname in self.import_aliases:
                    hint = f"import:{self.import_aliases[fname]}"
                self.refs.append(
                    RawReference(
                        file_path=self.file_path,
                        source_id=src_id,
                        line=node.lineno,
                        ref_kind="CALLS",
                        target_expr=fname,
                        hint_type=hint,
                    )
                )
        elif isinstance(func, ast.Attribute):
            method_name = func.attr
            receiver = func.value

            # Detect HTTP route calls like client.post("/api/v1/checkout"), skipping route decorators
            if not self._in_decorator and method_name.lower() in HTTP_METHODS and node.args:
                first_arg = node.args[0]
                if (
                    isinstance(first_arg, ast.Constant)
                    and isinstance(first_arg.value, str)
                    and first_arg.value.startswith("/")
                ):
                    self.refs.append(
                        RawReference(
                            file_path=self.file_path,
                            source_id=src_id,
                            line=node.lineno,
                            ref_kind="ROUTE_CALL",
                            target_expr=f"{method_name.upper()} {first_arg.value}",
                        )
                    )

            if isinstance(receiver, ast.Name):
                recv_id = receiver.id
                if recv_id in ("self", "cls") and cls_name:
                    self.refs.append(
                        RawReference(
                            file_path=self.file_path,
                            source_id=src_id,
                            line=node.lineno,
                            ref_kind="CALLS",
                            target_expr=f"{cls_name}.{method_name}",
                            hint_type=f"self:{cls_name}",
                        )
                    )
                elif recv_id in cur_vars:
                    var_type = cur_vars[recv_id]
                    imp_hint = self.import_aliases.get(var_type, "")
                    self.refs.append(
                        RawReference(
                            file_path=self.file_path,
                            source_id=src_id,
                            line=node.lineno,
                            ref_kind="CALLS",
                            target_expr=f"{var_type}.{method_name}",
                            hint_type=f"import_class:{imp_hint}" if imp_hint else f"type:{var_type}",
                        )
                    )
                elif recv_id in self.module_aliases:
                    mod_target = self.module_aliases[recv_id]
                    self.refs.append(
                        RawReference(
                            file_path=self.file_path,
                            source_id=src_id,
                            line=node.lineno,
                            ref_kind="CALLS",
                            target_expr=method_name,
                            hint_type=f"import:{mod_target}::{method_name}",
                        )
                    )
                elif recv_id in self.import_aliases:
                    imp_target = self.import_aliases[recv_id]
                    self.refs.append(
                        RawReference(
                            file_path=self.file_path,
                            source_id=src_id,
                            line=node.lineno,
                            ref_kind="CALLS",
                            target_expr=f"{recv_id}.{method_name}",
                            hint_type=f"import_class:{imp_target}",
                        )
                    )
                elif method_name not in PYTHON_BUILTINS_IGNORE:
                    self.refs.append(
                        RawReference(
                            file_path=self.file_path,
                            source_id=src_id,
                            line=node.lineno,
                            ref_kind="CALLS",
                            target_expr=f"{recv_id}.{method_name}",
                        )
                    )
            elif (
                isinstance(receiver, ast.Attribute)
                and isinstance(receiver.value, ast.Name)
                and receiver.value.id == "self"
                and cls_name
            ):
                bound_type = self.class_attr_types.get((cls_name, receiver.attr), "")
                if bound_type:
                    imp_hint = self.import_aliases.get(bound_type, "")
                    self.refs.append(
                        RawReference(
                            file_path=self.file_path,
                            source_id=src_id,
                            line=node.lineno,
                            ref_kind="CALLS",
                            target_expr=f"{bound_type}.{method_name}",
                            hint_type=f"import_class:{imp_hint}" if imp_hint else f"type:{bound_type}",
                        )
                    )
                else:
                    self.refs.append(
                        RawReference(
                            file_path=self.file_path,
                            source_id=src_id,
                            line=node.lineno,
                            ref_kind="CALLS",
                            target_expr=method_name,
                        )
                    )

        self.generic_visit(node)


def parse_python_file(file_path: str, source: str) -> tuple[list[SymbolNode], list[RawReference]]:
    try:
        tree = ast.parse(source, filename=file_path)
    except SyntaxError:
        mod_node = SymbolNode(
            symbol_id=f"{file_path}::<module>",
            name=posixpath.basename(file_path),
            qualified_name="<module>",
            kind="module",
            language="python",
            file_path=file_path,
            start_line=1,
            end_line=max(1, len(source.splitlines())),
            signature=f"module {file_path} (syntax-error)",
        )
        return [mod_node], []
    extractor = _PythonFileExtractor(file_path, source)
    return extractor.extract(tree)


# ---------------------------------------------------------------------------
# Polyglot Lexical + Brace-Scope Parser (TypeScript / JavaScript / Go)
# ---------------------------------------------------------------------------

_TS_IMPORT_RE = re.compile(
    r"""^\s*import\s+(?:type\s+)?(?:(?P<clauses>.+?)\s+from\s+)?['"](?P<spec>[^'"]+)['"]""",
    re.MULTILINE,
)
_TS_CLASS_RE = re.compile(
    r"""^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?(?P<kind>class|interface)\s+(?P<name>[A-Za-z_$][\w$]*)(?:\s+extends\s+(?P<base>[A-Za-z_$][\w$]*))?"""
)
_TS_FUNC_RE = re.compile(
    r"""^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+(?P<name>[A-Za-z_$][\w$]*)\s*\((?P<params>[^)]*)\)"""
)
_TS_ARROW_RE = re.compile(
    r"""^\s*(?:export\s+)?(?:const|let)\s+(?P<name>[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?\((?P<params>[^)]*)\)\s*(?::[^=]+)?=>"""
)
_TS_METHOD_RE = re.compile(
    r"""^\s*(?:public\s+|private\s+|protected\s+|static\s+|readonly\s+|async\s+)*(?P<name>[A-Za-z_$][\w$]*)\s*\((?P<params>[^)]*)\)\s*(?::\s*[^{;]+)?\{"""
)
_GO_FUNC_RE = re.compile(
    r"""^\s*func\s+(?:\(\s*\w+\s+\*?(?P<recv>[A-Za-z_]\w*)\s*\)\s*)?(?P<name>[A-Za-z_]\w*)\s*\((?P<params>[^)]*)\)"""
)
_CALL_SCAN_RE = re.compile(r"""(?:(?P<recv>[A-Za-z_$][\w$]*)\.)?(?P<fn>[A-Za-z_$][\w$]*)\s*\(""")
_ROUTE_STRING_RE = re.compile(
    r"""(?:fetch|\.(?P<verb>get|post|put|delete|patch))\s*\(\s*[`'"](?P<url>/api/[^`'?\s"]+)[`'"]""",
    re.IGNORECASE,
)


def _mask_comments_and_strings(source: str) -> str:
    """Replace comments and string contents with spaces while preserving exact newlines and offsets."""
    out = list(source)
    n = len(source)
    i = 0
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                out[i] = " "
                i += 1
        elif ch == "/" and nxt == "*":
            out[i] = " "
            out[i + 1] = " "
            i += 2
            while i < n:
                if source[i] == "*" and (i + 1 < n and source[i + 1] == "/"):
                    out[i] = " "
                    out[i + 1] = " "
                    i += 2
                    break
                if source[i] != "\n":
                    out[i] = " "
                i += 1
        elif ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if source[i] == "\\" and i + 1 < n:
                    if source[i] != "\n":
                        out[i] = " "
                    if source[i + 1] != "\n":
                        out[i + 1] = " "
                    i += 2
                    continue
                if source[i] == quote:
                    i += 1
                    break
                if source[i] != "\n":
                    out[i] = " "
                i += 1
        else:
            i += 1
    return "".join(out)


def _resolve_ts_import_spec(file_path: str, spec: str) -> str:
    if not spec.startswith("."):
        return spec
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(file_path), spec))
    return re.sub(r"\.(ts|tsx|js|mjs|jsx)$", "", joined).replace("/", ".")


def _find_matching_brace_end(masked_lines: list[str], start_idx: int) -> int:
    depth = 0
    opened = False
    for idx in range(start_idx, len(masked_lines)):
        for ch in masked_lines[idx]:
            if ch == "{":
                depth += 1
                opened = True
            elif ch == "}":
                depth -= 1
                if opened and depth <= 0:
                    return idx + 1
    return start_idx + 1


def parse_polyglot_file(file_path: str, source: str, language: str) -> tuple[list[SymbolNode], list[RawReference]]:
    raw_lines = source.splitlines()
    masked = _mask_comments_and_strings(source)
    masked_lines = masked.splitlines()
    total_lines = max(1, len(raw_lines))

    module_id = f"{file_path}::<module>"
    symbols: list[SymbolNode] = [
        SymbolNode(
            symbol_id=module_id,
            name=posixpath.basename(file_path),
            qualified_name="<module>",
            kind="module",
            language=language,
            file_path=file_path,
            start_line=1,
            end_line=total_lines,
            signature=f"module {file_path}",
        )
    ]
    refs: list[RawReference] = []
    import_aliases: dict[str, str] = {}

    if language in ("typescript", "javascript"):
        for match in _TS_IMPORT_RE.finditer(source):
            spec = match.group("spec")
            clauses = (match.group("clauses") or "").strip()
            line_no = source.count("\n", 0, match.start()) + 1
            resolved_mod = _resolve_ts_import_spec(file_path, spec)
            refs.append(
                RawReference(
                    file_path=file_path,
                    source_id=module_id,
                    line=line_no,
                    ref_kind="IMPORTS",
                    target_expr=resolved_mod,
                )
            )
            if clauses.startswith("{") and clauses.endswith("}"):
                for item in clauses[1:-1].split(","):
                    part = item.strip()
                    if not part:
                        continue
                    if " as " in part:
                        orig, alias = [x.strip() for x in part.split(" as ", 1)]
                    else:
                        orig = alias = part
                    import_aliases[alias] = f"{resolved_mod}::{orig}"
            elif clauses and "{" not in clauses:
                default_alias = clauses.split(",")[0].strip()
                if default_alias:
                    import_aliases[default_alias] = f"{resolved_mod}::{default_alias}"

    active_classes: list[tuple[str, int]] = []  # (class_name, end_line)
    callable_spans: list[tuple[SymbolNode, int, int]] = []

    for idx, mline in enumerate(masked_lines):
        line_no = idx + 1
        while active_classes and line_no > active_classes[-1][1]:
            active_classes.pop()

        if language == "go":
            gm = _GO_FUNC_RE.match(mline)
            if gm:
                recv = gm.group("recv") or ""
                fname = gm.group("name")
                end_ln = _find_matching_brace_end(masked_lines, idx)
                qual = f"{recv}.{fname}" if recv else fname
                kind = "method" if recv else "function"
                sym = SymbolNode(
                    symbol_id=f"{file_path}::{qual}",
                    name=fname,
                    qualified_name=qual,
                    kind=kind,
                    language=language,
                    file_path=file_path,
                    start_line=line_no,
                    end_line=end_ln,
                    signature=raw_lines[idx].strip().rstrip("{").strip(),
                )
                symbols.append(sym)
                callable_spans.append((sym, line_no, end_ln))
            continue

        cm = _TS_CLASS_RE.match(mline)
        if cm:
            ckind = cm.group("kind")
            cname = cm.group("name")
            base = cm.group("base") or ""
            end_ln = _find_matching_brace_end(masked_lines, idx)
            sym_id = f"{file_path}::{cname}"
            if base:
                hint = import_aliases.get(base, "")
                refs.append(
                    RawReference(
                        file_path=file_path,
                        source_id=sym_id,
                        line=line_no,
                        ref_kind="INHERITS",
                        target_expr=base,
                        hint_type=f"import:{hint}" if hint else "",
                    )
                )
            symbols.append(
                SymbolNode(
                    symbol_id=sym_id,
                    name=cname,
                    qualified_name=cname,
                    kind=ckind,
                    language=language,
                    file_path=file_path,
                    start_line=line_no,
                    end_line=end_ln,
                    signature=raw_lines[idx].strip().rstrip("{").strip(),
                )
            )
            if ckind == "class":
                active_classes.append((cname, end_ln))
            continue

        fm = _TS_FUNC_RE.match(mline) or _TS_ARROW_RE.match(mline)
        if fm:
            fname = fm.group("name")
            end_ln = _find_matching_brace_end(masked_lines, idx)
            sym = SymbolNode(
                symbol_id=f"{file_path}::{fname}",
                name=fname,
                qualified_name=fname,
                kind="function",
                language=language,
                file_path=file_path,
                start_line=line_no,
                end_line=end_ln,
                signature=raw_lines[idx].strip().rstrip("{").strip(),
            )
            symbols.append(sym)
            callable_spans.append((sym, line_no, end_ln))
            continue

        if active_classes:
            mm = _TS_METHOD_RE.match(mline)
            if mm:
                mname = mm.group("name")
                if mname not in POLYGLOT_KEYWORDS_IGNORE and mname != "constructor":
                    cls_name = active_classes[-1][0]
                    end_ln = _find_matching_brace_end(masked_lines, idx)
                    qual = f"{cls_name}.{mname}"
                    sym = SymbolNode(
                        symbol_id=f"{file_path}::{qual}",
                        name=mname,
                        qualified_name=qual,
                        kind="method",
                        language=language,
                        file_path=file_path,
                        start_line=line_no,
                        end_line=end_ln,
                        signature=raw_lines[idx].strip().rstrip("{").strip(),
                    )
                    symbols.append(sym)
                    callable_spans.append((sym, line_no, end_ln))

    # Extract function/method calls & cross-stack HTTP API route invocations
    for sym, s_line, e_line in callable_spans:
        enclosing_cls = sym.qualified_name.split(".")[0] if "." in sym.qualified_name else ""
        for idx in range(s_line - 1, min(e_line, len(masked_lines))):
            ln_no = idx + 1
            mline = masked_lines[idx]
            rline = raw_lines[idx]

            for rm in _ROUTE_STRING_RE.finditer(rline):
                verb = (rm.group("verb") or "POST").upper()
                url = rm.group("url")
                refs.append(
                    RawReference(
                        file_path=file_path,
                        source_id=sym.symbol_id,
                        line=ln_no,
                        ref_kind="ROUTE_CALL",
                        target_expr=f"{verb} {url}",
                    )
                )

            if idx == s_line - 1:
                continue  # Skip declaration header line itself

            for cm in _CALL_SCAN_RE.finditer(mline):
                recv = cm.group("recv") or ""
                fn = cm.group("fn")
                if fn in POLYGLOT_KEYWORDS_IGNORE or recv in ("console", "Math", "JSON"):
                    continue
                if recv == "this" and enclosing_cls:
                    refs.append(
                        RawReference(
                            file_path=file_path,
                            source_id=sym.symbol_id,
                            line=ln_no,
                            ref_kind="CALLS",
                            target_expr=f"{enclosing_cls}.{fn}",
                            hint_type=f"self:{enclosing_cls}",
                        )
                    )
                elif not recv:
                    hint = import_aliases.get(fn, "")
                    refs.append(
                        RawReference(
                            file_path=file_path,
                            source_id=sym.symbol_id,
                            line=ln_no,
                            ref_kind="CALLS",
                            target_expr=fn,
                            hint_type=f"import:{hint}" if hint else "",
                        )
                    )
                else:
                    imp_hint = import_aliases.get(recv, "")
                    refs.append(
                        RawReference(
                            file_path=file_path,
                            source_id=sym.symbol_id,
                            line=ln_no,
                            ref_kind="CALLS",
                            target_expr=f"{recv}.{fn}",
                            hint_type=f"import_class:{imp_hint}" if imp_hint else "",
                        )
                    )

    return symbols, refs


def parse_source_file(file_path: str, source: str, language: str) -> tuple[list[SymbolNode], list[RawReference]]:
    if language == "python":
        return parse_python_file(file_path, source)
    return parse_polyglot_file(file_path, source, language)
