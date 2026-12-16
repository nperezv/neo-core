"""Narrow, side-effect-free operations for a conversational confirmation."""

import re

# Accept a single literal print or a single bounded integer operation. Rebuild the
# command from the captures. The interpreter and flags are fixed by the server.
_PRINT = re.compile(
    r"""python3? +(?:-I +-S +)?-c +(?P<q>['"]) *print\( *(?:"""
    r"(?P<a>0|[1-9][0-9]{0,8}) *(?P<op>[+*-]) *(?P<b>0|[1-9][0-9]{0,8})"
    r"""|(?P<s>['"])(?P<text>[a-zA-ZáéíóúÁÉÍÓÚüÜñÑ0-9][a-zA-ZáéíóúÁÉÍÓÚüÜñÑ0-9 ,.]{0,79})(?P=s)"""
    r") *\) *(?P=q)"
)


def simple_python(args: dict) -> tuple[str, str] | None:
    if set(args) - {"command", "cwd", "timeout_seconds"} or args.get("cwd", ".") != ".":
        return None
    timeout = args.get("timeout_seconds", 30)
    if type(timeout) is not int or not 5 <= timeout <= 120:
        return None
    command = args.get("command")
    if not isinstance(command, str) or len(command) > 160:
        return None
    m = _PRINT.fullmatch(command)
    if not m or m["q"] == m["s"]:
        return None
    if m["text"]:
        value = f'"{m["text"]}"'
        label = "imprimir el texto indicado en el entorno aislado"
    else:
        value = f"{m['a']} {m['op']} {m['b']}"
        op = {"+": "más", "-": "menos", "*": "por"}[m["op"]]
        label = f"calcular {m['a']} {op} {m['b']} en el entorno aislado"
    return f"python3 -I -S -c 'print({value})'", label
