"""Pure tokenizers over bounded strings. Nothing here expands, substitutes or executes anything."""

_WS = " \t"
_POSIX_OPS = "|&;<>()"
_CONTROL_OPS = {"|", "||", "&", "&&", ";", "(", ")", "|&", ";;"}  # end a command; others redirect


def split_windows(s: str) -> tuple[list[str], list[tuple[int, int]], bool]:
    """CommandLineToArgvW rules: program name up to the first space (or between quotes), then 2n backslashes +
    quote -> n backslashes and a quote toggle, 2n+1 -> n backslashes and a literal quote, "" inside quotes ->
    literal quote. Returns args, raw spans and whether the text ended inside a quote."""
    args: list[str] = []
    spans: list[tuple[int, int]] = []
    n, i = len(s), 0
    while i < n and s[i] in _WS:
        i += 1
    if i >= n:
        return args, spans, False
    start = i
    if s[i] == '"':
        j = s.find('"', i + 1)
        if j < 0:
            return [s[i + 1:]], [(start, n)], True
        args.append(s[i + 1:j])
        i = j + 1
    else:
        while i < n and s[i] not in _WS:
            i += 1
        args.append(s[start:i])
    spans.append((start, i))
    inq = False
    while True:
        while i < n and s[i] in _WS:
            i += 1
        if i >= n:
            return args, spans, inq
        start, buf = i, []
        while i < n and (inq or s[i] not in _WS):
            c = s[i]
            if c == "\\":
                k = i
                while i < n and s[i] == "\\":
                    i += 1
                count = i - k
                if i < n and s[i] == '"':
                    buf.append("\\" * (count // 2))
                    if count % 2:
                        buf.append('"')
                        i += 1
                else:
                    buf.append("\\" * count)
            elif c == '"':
                if inq and i + 1 < n and s[i + 1] == '"':
                    buf.append('"')
                    i += 2
                else:
                    inq = not inq
                    i += 1
            else:
                buf.append(c)
                i += 1
        args.append("".join(buf))
        spans.append((start, i))


def split_posix(s: str) -> tuple[list[tuple[str, bool, int, int]], bool]:
    """POSIX shell words and operators: (text, is_operator, start, end). Quotes and backslashes are removed as a
    shell would; $ expansions and globs stay literal text. Returns items and whether a quote was left open."""
    out: list[tuple[str, bool, int, int]] = []
    n, i = len(s), 0
    while i < n:
        c = s[i]
        if c in _WS:
            i += 1
        elif c == "\n":
            out.append((";", True, i, i + 1))
            i += 1
        elif c in _POSIX_OPS:
            j = i
            while j < n and j - i < 3 and s[j] in _POSIX_OPS:
                j += 1
            out.append((s[i:j], True, i, j))
            i = j
        else:
            start, buf = i, []
            while i < n and s[i] not in _WS + "\n" + _POSIX_OPS:
                c = s[i]
                if c == "'":
                    j = s.find("'", i + 1)
                    if j < 0:
                        buf.append(s[i + 1:])
                        out.append(("".join(buf), False, start, n))
                        return out, True
                    buf.append(s[i + 1:j])
                    i = j + 1
                elif c == '"':
                    i += 1
                    while i < n and s[i] != '"':
                        if s[i] == "\\" and i + 1 < n and s[i + 1] in '"\\$`\n':
                            i += 1
                        buf.append(s[i])
                        i += 1
                    if i >= n:
                        out.append(("".join(buf), False, start, n))
                        return out, True
                    i += 1
                elif c == "\\" and i + 1 < n:
                    buf.append(s[i + 1])
                    i += 2
                else:
                    buf.append(c)
                    i += 1
            out.append(("".join(buf), False, start, i))
    return out, False


def posix_segments(s: str) -> tuple[list[list[str]], list[str], bool]:
    """Words grouped into simple commands, the operators between them, and the open-quote flag. Redirection
    targets are dropped from the words (the operator is kept)."""
    items, open_quote = split_posix(s)
    segments: list[list[str]] = [[]]
    ops: list[str] = []
    skip, prev_end = False, -1
    for text, is_op, start, end in items:
        if is_op:
            ops.append(text)
            if text in _CONTROL_OPS:
                segments.append([])
                skip = False
            else:
                if prev_end == start and segments[-1] and segments[-1][-1].isdigit():
                    segments[-1].pop()  # the 2 of 2>&1 is a file descriptor, not an argument
                skip = True
        elif skip:
            skip = False
        else:
            segments[-1].append(text)
        prev_end = end
    return [g for g in segments if g], ops, open_quote


def cmd_segments(s: str) -> tuple[list[str], list[str], bool]:
    """cmd.exe /c text: carets escape the next character outside quotes; & && | || ( ) separate commands; < >
    >> redirect (target dropped). Returns caret-resolved segment texts (quotes kept), operators, open-quote flag."""
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]  # cmd strips one outer quote pair from /c text
    segments: list[str] = []
    ops: list[str] = []
    buf: list[str] = []
    n, i, inq = len(s), 0, False
    while i < n:
        c = s[i]
        if c == '"':
            inq = not inq
            buf.append(c)
        elif inq:
            buf.append(c)
        elif c == "^":
            if i + 1 < n:
                buf.append(s[i + 1])
                i += 1
        elif c in "&|()":
            op = c + c if c in "&|" and i + 1 < n and s[i + 1] == c else c
            ops.append(op)
            segments.append("".join(buf))
            buf = []
            i += len(op) - 1
        elif c in "<>":
            op = c + c if c == ">" and i + 1 < n and s[i + 1] == ">" else c
            if buf and buf[-1].isdigit() and (len(buf) == 1 or buf[-2] in _WS):
                buf.pop()  # 2> / 1>
            i += len(op)
            if i + 1 < n and s[i] == "&" and s[i + 1].isdigit():
                op += "&"
                i += 1
            ops.append(op)
            while i < n and s[i] in _WS:
                i += 1
            while i < n and s[i] not in _WS + "&|<>()":
                i += 1
            continue
        else:
            buf.append(c)
        i += 1
    segments.append("".join(buf))
    return [g for g in segments if g.strip()], ops, inq


def code_operators(s: str) -> list[str]:
    """Pipes, separators and redirections outside quotes in PowerShell-like code text (backtick escapes)."""
    ops: list[str] = []
    n, i, quote = len(s), 0, ""
    while i < n:
        c = s[i]
        if c == "`":
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
        elif c in "'\"":
            quote = c
        elif c in "|;>":
            op = c + c if c in "|>" and i + 1 < n and s[i + 1] == c else c
            ops.append(op)
            i += len(op)
            continue
        elif c == "&" and i + 1 < n and s[i + 1] == "&":
            ops.append("&&")
            i += 2
            continue
        i += 1
    return ops
