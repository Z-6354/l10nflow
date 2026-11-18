import re
from urllib.parse import urlsplit

from l10n_platform.domain.errors import DomainError

TOKEN = re.compile(r"\{\{\s*(#if|#unless|#each|/if|/unless|/each|else)?\s*([^{}]*?)\s*\}\}")
PATH = re.compile(r"(?:this|[A-Za-z_][A-Za-z0-9_]*)(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
MAX_DEPTH, MAX_OUTPUT, MAX_ITEMS, MAX_BODY = 10, 1_000_000, 1000, 65536
MISSING = object()
ESCAPE = {
    "\\": "\\\\",
    "`": "\\`",
    "*": "\\*",
    "_": "\\_",
    "[": "\\[",
    "]": "\\]",
    "<": "\\<",
    ">": "\\>",
    "|": "\\|",
}


def _error(code="TEMPLATE_INVALID"):
    return DomainError(code, 422, "模板内容无效")


def parse(body: str):
    if len(body.encode()) > MAX_BODY:
        raise _error()
    root, stack, position, depth = [], [], 0, 0
    current = root
    for match in TOKEN.finditer(body):
        if match.start() > position:
            current.append(("text", body[position : match.start()]))
        keyword, expression = match.group(1), (match.group(2) or "").strip()
        if keyword is None:
            if not PATH.fullmatch(expression):
                raise _error()
            current.append(("var", expression))
        elif keyword in ("#if", "#unless", "#each"):
            if not PATH.fullmatch(expression):
                raise _error()
            node = [keyword, expression, [], []]
            current.append(node)
            stack.append((keyword, current, node))
            current = node[2]
            depth += 1
            if depth > MAX_DEPTH:
                raise _error()
        elif keyword == "else":
            if not stack or stack[-1][0] not in ("#if", "#unless"):
                raise _error()
            current = stack[-1][2][3]
        else:
            expected = keyword[1:]
            if not stack or stack[-1][0] != "#" + expected:
                raise _error()
            _, parent, _ = stack.pop()
            current = parent
            depth -= 1
        position = match.end()
    if position < len(body):
        current.append(("text", body[position:]))
    if stack:
        raise _error()
    return root


def resolve(root, current, path):
    if path == "this":
        return current if current is not None else MISSING
    parts = path.split(".")
    if current is not None and isinstance(current, dict) and parts[0] in current:
        value = current
    elif parts[0] == "this":
        value = current
        parts = parts[1:]
        if not parts:
            return value if value is not None else MISSING
    else:
        value = root
    for part in parts:
        if not isinstance(value, dict) or part not in value:
            return MISSING
        value = value[part]
    return value


def format_value(value):
    if isinstance(value, str):
        if value.startswith("https://"):
            parsed = urlsplit(value)
            if (
                parsed.hostname
                and not parsed.username
                and not parsed.password
                and not any(ord(c) < 32 or c.isspace() for c in value)
            ):
                return value
        return "".join(ESCAPE.get(char, char) for char in value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    raise _error("TEMPLATE_FIELD_INVALID")


def truthy(value):
    if value is MISSING or value is None or value is False:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, (str, list, dict)):
        return len(value) > 0
    return True


def _render(nodes, root, current, output):
    for node in nodes:
        if node[0] == "text":
            output.append(node[1])
        elif node[0] == "var":
            value = resolve(root, current, node[1])
            if value is MISSING:
                raise _error("TEMPLATE_FIELD_MISSING")
            output.append(format_value(value))
        elif node[0] in ("#if", "#unless"):
            value = resolve(root, current, node[1])
            branch = node[2] if truthy(value) == (node[0] == "#if") else node[3]
            _render(branch, root, current, output)
        else:
            value = resolve(root, current, node[1])
            if value is MISSING:
                raise _error("TEMPLATE_FIELD_MISSING")
            if not isinstance(value, list) or len(value) > MAX_ITEMS:
                raise _error()
            for item in value:
                if not isinstance(item, (dict, str, int, float, bool)):
                    raise _error()
                _render(node[2], root, item, output)


def render(body: str, context: dict) -> str:
    output = []
    _render(parse(body), context, None, output)
    text = "".join(output)
    if len(text.encode()) > MAX_OUTPUT:
        raise _error("TEMPLATE_OUTPUT_TOO_LARGE")
    return text


def missing_required(context, required):
    missing = []
    for path in required:
        value = resolve(context, None, path)
        if value is MISSING or value is None or value == "":
            missing.append(path)
    if missing:
        raise DomainError("TEMPLATE_FIELD_MISSING", 422, "模板必填字段缺失：" + "、".join(missing))
