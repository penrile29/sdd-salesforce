#!/usr/bin/env python3
"""PreToolUse (Bash) hook of sdd-salesforce: protects the project's org and the release gate.

It only acts inside a project with sdd.config.json (the one of the folder each command runs in, following the `cd`s
of the call) and on sf or sfdx commands, wherever they are: after `npx`, `time`, `sudo` or `env`, inside `$(…)`,
backticks, parentheses or `bash -c '…'`. For each one it:
- denies pointing at an org other than the project's org_alias (--target-org, -o, --targetusername, -u, in any of
  their forms and even if repeated), and SF_TARGET_ORG or SFDX_DEFAULTUSERNAME pointing at another one;
- denies `sf config set target-org <other>` and `sf alias set <org_alias>=…`, which would redefine the project's org;
- denies a command that touches an org without an explicit --target-org, unless the project's local target-org
  (.sf/config.json) is its own: the default org may belong to another project. Only local commands are exempt
  (org list, org login, alias list, config get, project generate, plugins, help…);
- if sdd.config.json cannot be read or has no org_alias, denies every command that touches an org until it is fixed;
- asks for confirmation (ask) for `sf agent publish` and `sf agent activate`, which are the release gate, and, with
  strict autonomy, for a deployment that is not --dry-run. With the light profile (method.profile), neither asks: they
  are automatic in the project's org, which is still the only one allowed.
A heredoc body is not checked only when it is data: it goes to cat or tee (to stdout or to a file that is not a
script), or it is the text of "$(cat <<EOF …)" in git commit, git tag or gh pr|issue|release; and every other command
of the call is harmless (cat, echo, ls, mkdir, git add…; git commit or git tag only if no body goes to a file, because
git runs the repository's hooks). Any other body (bash <<EOF, … | bash, cat f | bash, make, eval "$(cat <<EOF …)",
source /dev/stdin <<EOF) is checked.
It does not see scripts that call sf internally nor MCP tools: the method's rule covers that. On a failure of its own,
it decides nothing.

Usage: python3 sf_guard.py            (reads the JSON event from stdin)
       python3 sf_guard.py --self-test
"""

import json
import os
import re
import shlex
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import project as P  # noqa: E402

SHELL_C = re.compile(r"""(?:^|[\s;&|(])(?:bash|sh|zsh)\s+(?:-\w*c\w*)\s+(?P<q>['"])(?P<body>.*?)(?P=q)""", re.DOTALL)
EVAL = re.compile(r"""(?:^|[\s;&|(])eval\s+(?P<q>['"])(?P<body>.*?)(?P=q)""", re.DOTALL)
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
ORG_VARS = ("SF_TARGET_ORG", "SFDX_DEFAULTUSERNAME")
LONG_FLAGS = ("--target-org", "--targetusername")
SHORT_FLAGS = ("-o", "-u")
LOCAL_COMMANDS = ("", "org list", "org login", "org logout", "org create", "alias list", "alias unset", "config get",
                  "config list", "config unset", "project generate", "template", "plugins", "version", "help", "update",
                  "autocomplete", "info", "doctor", "search", "commands", "which", "whatsnew", "lightning generate",
                  "apex generate", "schema generate", "force:project:create", "force:alias:list", "force:org:list",
                  "force:auth", "auth", "code-analyzer", "scanner", "project convert", "project list",
                  "static-resource generate", "visualforce generate", "analytics generate", "force:source:convert",
                  "force:mdapi:convert", "force:apex:class:create", "force:lightning")
RELEASE = ("agent publish", "agent activate")
SF_TOPICS = ("project", "org", "data", "apex", "agent", "alias", "config", "package", "community", "schema", "sobject",
             "lightning", "flow", "deploy", "retrieve", "force:source:deploy", "force:data:soql:query")
USE_DEV_HUB = ("org create scratch", "org delete scratch", "org resume scratch", "org create shape", "package",
               "force:org:create", "force:package")


def tokens(segment):
    """The words of a command. If a piece was left with a stray double quote (when splitting at a $( inside quotes),
    that quote is removed before reading it."""
    for candidate in (segment, segment.replace('"', "") if segment.count('"') % 2 else None):
        if candidate is None:
            continue
        try:
            return shlex.split(candidate)
        except ValueError:
            pass
    return segment.replace('"', "").replace("'", "").split()


HEREDOC = re.compile(r"""<<(?P<dash>-?)[ \t]*(?:(?P<q>['"])(?P<qword>[^'"\n]+)(?P=q)|(?P<word>[A-Za-z_][A-Za-z0-9_.\-]*))""")
HEREDOC_SINKS = ("cat", "tee")  # the only commands whose heredoc body may be data
# commands that take "$(cat <<EOF …)" as text and never run it, even with a pipe after them (not echo nor printf)
TEXT_CONSUMERS = (("git", "commit"), ("git", "tag"), ("gh", "pr"), ("gh", "issue"), ("gh", "release"))
# The only commands that may share a call with a heredoc whose body is left out as data: none of them runs a file, a
# shell or code configured in the repository. git and gh can run the repository's filters and hooks, so they only
# count when no data body is written to a file.
HARMLESS = ("cat", "tee", "echo", "printf", "ls", "mkdir", "cd", "pwd", "true", "wc", "head", "tail")
HARMLESS_SUB = {"git": ("add", "status", "commit", "tag"), "gh": ("pr", "issue", "release")}
PLACEHOLDER = re.compile("\x00(\\d+)\x00")  # where strip_heredocs took a heredoc body out
SCRIPT_EXTENSIONS = (".sh", ".bash", ".zsh", ".ksh", ".command")
# a group or a control structure: its output, the heredoc's included, can be piped to a shell after it ends
GROUPING = re.compile(r"(?:^|[\s;&|(])(?:\{|\}|do|done|then|else|elif|fi|function)(?=[\s;&|)]|$)")


def command_words(text):
    """The words of the last simple command of text, without the assignments that precede it."""
    f = strip_keywords(tokens(text))
    while f and ASSIGNMENT.match(f[0]):
        f = f[1:]
    return f


def redirect_targets(f):
    """The files a command writes to: the targets of > and >>, and the arguments of tee."""
    out = []
    for k, x in enumerate(f):
        m = re.match(r"^(?:\d|&)?>>?(.*)$", x)
        if m:
            out.append(m.group(1) or (f[k + 1] if k + 1 < len(f) else ""))
    if f[:1] == ["tee"]:
        out += [x for x in f[1:] if not x.startswith("-") and not re.match(r"^(?:\d|&)?>", x)]
    return [t for t in out if t]


def only_harmless(code, writes_files):
    """True if every simple command of code (with its data bodies already left out) is in the allow list, read
    literally: an assignment, a path or a keyword before the command (PATH=. ls, ./ls, coproc cat) is not. With a data
    body written to a file, git and gh are not either: they can run the repository's filters and hooks."""
    for seg in split_commands(code):
        f = [x for x in tokens(seg) if x.strip("()")]
        if not f or f[0] in HARMLESS:
            continue
        if not writes_files and len(f) > 1 and f[1] in HARMLESS_SUB.get(f[0], ()):
            continue
        return False
    return True


def heredoc_is_data(code_before, rest, enclosing):
    """True if a heredoc body is only data, so the guard may leave it out. Allow list, fail-safe: the body goes to cat
    or tee, with no pipe after it, to stdout or to a file that is not a script; or it is the text of
    "$(cat <<EOF …)" in git commit, git tag or gh pr|issue|release. Anything else is checked."""
    f = command_words(code_before)
    if not f or f[0] not in HEREDOC_SINKS or "|" in rest:
        return False
    targets = redirect_targets(f + tokens(rest))
    if any(t.endswith(SCRIPT_EXTENSIONS) or t.startswith(("(", ">(", "<(")) for t in targets):  # >(bash) is a process
        return False
    if enclosing is None:
        return True
    words, quoted = enclosing
    return quoted and not targets and any(tuple(words[:len(c)]) == c for c in TEXT_CONSUMERS)


def strip_heredocs(text, keep_all=False):
    """(code, bodies, expansions): the command without any heredoc body, with a placeholder line (NUL n NUL) where body
    n was, so that the guard checks each body in its place and apart from the code, as its own script: a quote in a
    body (Today's work) cannot hide the code around it, and an assignment or a cd after the heredoc does not apply to
    it. bodies[n] is the body to check, or None if it is only data (heredoc_is_data): `cat > notes.md <<EOF` or
    `git commit -m "$(cat <<'EOF' …)"` with `sf agent activate` inside only write text. Any other body is checked
    (bash <<EOF, cat <<EOF | bash, eval "$(cat <<EOF …)", source /dev/stdin), and every body is if the call has a group
    or a control structure or a command outside the allow list of only_harmless (bash f, cat f | bash, make, case …),
    or if the text is itself a body that the guard checks (keep_all). expansions[n] is, for a body whose delimiter has
    no quotes and that has $( or a backtick, the body as the shell expands it (its quotes and # are literal, so they
    are blanked); otherwise None. Fail-safe: with a heredoc that is never closed (a false match, such as $((a<<b))), a
    text body inside $( … ) with a ) that has no ( before it (bash 3.2 ends the substitution there: EOF), EOF ), x)) or
    a NUL in the text, it returns (text, [], []): the whole text is checked as code, as in 0.6.0."""
    if "\x00" in text:
        return text, [], []
    out, quote, pending, i, n = [], None, [], 0, len(text)
    # stack of open contexts: ("subst", quote outside, index of the command that contains it) for $( and `,
    # ("paren", None, index) for a bare ( or a <( / >(
    stack, cmd_start, bodies, marks = [], 0, [], []

    def enclosing():
        if any(s[0] == "paren" for s in stack):
            return ([], False)  # inside ( … ): a pipe after the ) would run the body
        substs = [s for s in stack if s[0] in ("subst", "proc", "tick")]
        if not substs:
            return None
        if len(substs) > 1 or substs[-1][0] != "subst":
            return ([], False)  # nested, a backtick or <(…): never data
        _, outer_quote, start = substs[-1]
        opener = text.rfind("$(", start, cmd_start + 1)
        return command_words(text[start:opener]), outer_quote == '"'
    while i < n:
        c, two = text[i], text[i:i + 2]
        if quote == "'":
            quote = None if c == "'" else quote
        elif quote == "$'":  # ANSI-C quotes: \' does not close them
            if c == "\\" and i + 1 < n:
                out.append(text[i:i + 2])
                i += 2
                continue
            if c == "'":
                quote = None
        elif quote == '"':
            if two == "$(" or c == "`":
                stack.append(("subst" if two == "$(" else "tick", '"', cmd_start))
                quote, i = None, i + (2 if two == "$(" else 1)
                cmd_start = i
                out.append(two if two == "$(" else c)
                continue
            if c == "\\" and i + 1 < n:
                out.append(text[i:i + 2])
                i += 2
                continue
            if c == '"':
                quote = None
        elif two == "$'" and (i == 0 or text[i - 1] != "$"):  # $$'…' is the PID and normal quotes
            quote = "$'"
            out.append(two)
            i += 2
            continue
        elif c in "'\"":
            quote = c
        elif c == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        elif c == "#" and (i == 0 or text[i - 1] in " \t;&|(\n") and (i < 2 or text[i - 2] != "\\"):  # a comment
            end = text.find("\n", i)
            end = n if end < 0 else end
            out.append(text[i:end])
            i = end
            continue
        elif two in ("$(", "<(", ">("):
            stack.append(("subst" if two == "$(" else "proc", None, cmd_start))
            out.append(two)
            i += 2
            cmd_start = i
            continue
        elif c == "`" and stack and stack[-1][0] == "tick":
            quote, cmd_start = stack[-1][1], stack[-1][2]
            stack.pop()
        elif c == "`":
            stack.append(("tick", None, cmd_start))
            cmd_start = i + 1
        elif c == "(":
            stack.append(("paren", None, cmd_start))
            cmd_start = i + 1
        elif c == ")" and stack:
            kind, outer_quote, cmd_start = stack.pop()
            quote = outer_quote if kind == "subst" else None
        elif c in ";&|" or (c == "\n" and not pending):
            cmd_start = i + 1
        elif text.startswith("<<<", i):  # a here-string, not a heredoc
            out.append("<<<")
            i += 3
            continue
        elif text.startswith("<<", i):
            m = HEREDOC.match(text, i)
            if m:
                end = m.end()
                while True:  # the rest of the logical line: a \ at the end of a line continues it
                    end = text.find("\n", end)
                    if end < 0 or text[end - 1] != "\\":
                        break
                    end += 1
                rest = text[m.end():n if end < 0 else end].replace("\\\n", " ")
                context = enclosing()
                pending.append((m.group("qword") or m.group("word"), bool(m.group("dash")),
                                heredoc_is_data(text[cmd_start:i], rest, context),
                                redirect_targets(command_words(text[cmd_start:i]) + tokens(rest)), context is not None,
                                bool(m.group("q"))))
                out.append(m.group(0))
                i = m.end()
                continue
        elif c == "\n" and pending:
            out.append(c)
            i += 1
            marks.append((len(out), len(bodies), len(pending)))  # where the placeholders of these bodies go
            for word, dash, data, targets, in_subst, quoted in pending:
                closed, depth, lines = False, 0, []
                while i < n:
                    end = text.find("\n", i)
                    end = n if end < 0 else end
                    line, i = text[i:end], end + 1
                    if (line.lstrip("\t") if dash else line) == word:
                        closed = True
                        break
                    for ch in line if data and in_subst else "":  # bash 3.2 ends $( … ) at a ) without its (
                        depth += {"(": 1, ")": -1}.get(ch, 0)
                        if depth < 0:
                            return text, [], []
                    lines.append(line)
                if not closed:
                    return text, [], []
                bodies.append((data, targets, "\n".join(lines), quoted))
            pending, cmd_start = [], i
            continue
        out.append(c)
        i += 1
    if pending:
        return text, [], []
    code, keep = "".join(out), keep_all
    if any(b[0] for b in bodies):
        writes_files = any(data and targets for data, targets, _, _ in bodies)
        keep = keep or GROUPING.search(code) or not only_harmless(code, writes_files)  # { …; } | bash, make
    checked = [body if keep or not data else None for data, _, body, _ in bodies]
    expansions = [re.sub(r"['\"#]", " ", body) if not quoted and ("$(" in body or "`" in body) else None
                  for _, _, body, quoted in bodies]
    for at, first, count in reversed(marks):
        out.insert(at, "".join("\x00%d\x00\n" % k for k in range(first, first + count)))
    return "".join(out), checked, expansions


def split_commands(text):
    """Splits a command into its simple commands, like the shell: at &&, ||, ;, |, &, newlines, parentheses, $( and
    backticks, and at { and } when they stand alone. It does not split inside single quotes; inside double quotes, a $(
    or a backtick opens code until it closes; ANSI-C quotes ($'…') end at a ' that is not escaped. A backslash at the
    end of a line, outside quotes, continues the command. A comment (a # that starts a word, outside quotes) ends at the
    end of its line: its ' or " opens no quotes, and a backslash at its end continues nothing, as in the shell."""
    text = text or ""
    pieces, current, quote, stack, i = [], [], None, [], 0

    def cut():
        pieces.append("".join(current))
        del current[:]
    while i < len(text):
        c, two = text[i], text[i:i + 2]
        if quote == "'":
            current.append(c)
            quote = None if c == "'" else quote
        elif quote == '"':
            if two == "$(" or c == "`":
                cut()
                stack.append('"')
                quote = None
                i += 2 if two == "$(" else 1
                continue
            current.append(c)
            if c == "\\" and i + 1 < len(text):
                current.append(text[i + 1])
                i += 1
            elif c == '"':
                quote = None
        elif quote == "$'":
            current.append(c)
            if c == "\\" and i + 1 < len(text):
                current.append(text[i + 1])
                i += 1
            elif c == "'":
                quote = None
        elif two == "$'" and (i == 0 or text[i - 1] != "$"):  # $$'…' is the PID and normal quotes
            quote = "$'"
            current.append(two)
            i += 2
            continue
        elif c in "'\"":
            quote = c
            current.append(c)
        elif text.startswith("\\\n", i) or text.startswith("\\\r\n", i):  # a continued line
            current.append(" ")
            i += 2 if text[i + 1] == "\n" else 3
            continue
        elif c == "#" and (i == 0 or text[i - 1] in " \t;&|(\n") and (i < 2 or text[i - 2] != "\\"):
            end = text.find("\n", i)  # a comment, up to the end of its line: its ' or " opens no quotes
            i = len(text) if end < 0 else end
            continue
        elif two in ("&&", "||", "$(", "<(", ">("):
            cut()
            stack.append(None)
            i += 2
            continue
        elif c in ")`" and stack:
            cut()
            quote = stack.pop()
        elif c in ";|&\n()`":
            cut()
        elif c in "{}" and (i == 0 or text[i - 1] in " \t;") and (i + 1 == len(text) or text[i + 1] in " \t;\n"):
            cut()
        else:
            current.append(c)
            if c == "\\" and i + 1 < len(text):
                current.append(text[i + 1])
                i += 1
        i += 1
    cut()
    return [s.strip() for s in pieces if s.strip() and s.strip() != '"']


def segments(command, depth=0):
    """The simple commands of a Bash call: those of its code without the heredoc bodies, with what is inside bash -c
    and eval expanded; and, in the place of each heredoc, what the shell runs when it expands an unquoted body ($( … )
    and backticks) and, if the body is not only data, its own commands, read apart as its own script (whose heredocs
    are all checked)."""
    code, bodies, expansions = strip_heredocs(command or "", keep_all=depth > 0)
    inner = [m.group("body") for rx in (SHELL_C, EVAL) for m in rx.finditer(code)]
    out = []
    for seg in split_commands(code) + [s for body in inner for s in split_commands(body)]:
        rest = PLACEHOLDER.sub(" ", seg).strip()
        if rest:
            out.append(rest)
        for k in (int(x) for x in PLACEHOLDER.findall(seg)):
            if expansions[k] is not None:
                out += split_commands(expansions[k])
            if bodies[k] is not None:
                out += segments(bodies[k], depth + 1) if depth < 8 else split_commands(bodies[k])
    return out


WRAPPERS = ("npx", "time", "sudo", "env", "command", "exec", "nohup", "nice", "caffeinate", "xargs", "timeout",
            "watch", "bunx", "pnpm", "yarn")
SHELL_KEYWORDS = ("if", "then", "else", "elif", "while", "until", "do", "!", "coproc")
NON_EXECUTING = ("echo", "printf", "grep", "egrep", "fgrep", "rg", "cat", "less", "more", "head", "tail", "wc", "sort",
                 "diff", "true", "false", ":", "#")


def is_sf(token):
    return os.path.basename(token) in ("sf", "sfdx") or "salesforce/cli" in token


def strip_keywords(f):
    """The tokens of a command without the shell keywords that precede it (do, then, if, !…)."""
    while f and f[0] in SHELL_KEYWORDS:
        f = f[1:]
    return f


def sf_position(f):
    """Index of sf or sfdx if it is the command that runs: the first one, or after assignments and a wrapper (npx,
    sudo -u user, time -p, xargs -I{}…, with their options). None if the command is something else (echo sf …,
    git commit -m "sf …")."""
    i = 0
    while i < len(f) and ASSIGNMENT.match(f[i]):
        i += 1
    if i >= len(f):
        return None
    if is_sf(f[i]):
        return i
    if os.path.basename(f[i]) not in WRAPPERS:
        return None
    for j in range(i + 1, len(f)):
        if is_sf(f[j]):
            return j
    return None


def resolve(value, known):
    """Replaces $VAR and ${VAR} with their value if the call assigns it; if any is left unresolved, None."""
    def one(m):
        name = m.group(1) or m.group(2)
        return known[name] if name in known else "\0"
    r = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", one, value)
    return None if "\0" in r or "$" in r or "{}" in r or "`" in r else r


def org_values(f):
    """All the values of the org options of an sf command, in any of their forms."""
    vals = []
    for i, x in enumerate(f):
        if x in LONG_FLAGS + SHORT_FLAGS and i + 1 < len(f):
            vals.append(f[i + 1])
        elif any(x.startswith(op + "=") for op in LONG_FLAGS + SHORT_FLAGS):
            vals.append(x.split("=", 1)[1])
        elif any(x.startswith(op) and len(x) > 2 and not x.startswith("--") for op in SHORT_FLAGS):
            vals.append(x[2:])
    return vals


def decide(command, cwd):
    """(decision, reason): decision is 'deny', 'ask' or None."""
    here = os.path.abspath(cwd or os.getcwd())
    session = P.project_root(here)  # the session's project: a cd out of it does not switch the guard off
    asks, env = [], {}
    known = {}
    for seg in segments(command):
        f = strip_keywords(tokens(seg))
        if f[:1] == ["for"] or (f[:1] and f[0].startswith("#")):
            continue
        if f[:1] == ["cd"] and len(f) > 1:
            here = os.path.normpath(os.path.join(here, os.path.expanduser(f[1])))
            continue
        if f[:1] == ["export"]:
            f = f[1:]
        assigned = dict(m.groups() for m in (ASSIGNMENT.match(x) for x in f) if m)
        known.update(assigned)
        env.update({k: v for k, v in assigned.items() if k in ORG_VARS})
        root = P.project_root(here) or session
        if not root:
            continue
        if session and root != session and sf_position(f) is not None:
            return "deny", ("This session belongs to the project %s: do not run sf in another project (%s) from it; "
                            "open a session in its folder." % (session, root))
        org, method, conf, problem = P.config(root)
        for var, value in env.items():
            if org and value != org:
                return "deny", ('This project (%s) works only with the org "%s", and %s points to "%s".'
                                % (root, org, var, value))
        if f and os.path.basename(f[0]) in NON_EXECUTING:
            continue
        if f[:1] == ["git"] and f[1:2] and f[1] in ("commit", "log", "show", "diff", "grep", "tag"):
            continue
        # Fail-safe: an org option that points at another org, in a command that runs something, is denied even if the
        # command is not recognised as sf (a shell alias, $S, an odd wrapper).
        long_values = [x.split("=", 1)[1] if "=" in x else (f[k + 1] if k + 1 < len(f) else "")
                       for k, x in enumerate(f) if x.split("=", 1)[0] in LONG_FLAGS]
        idx = sf_position(f)
        via_var = bool(f) and f[0].startswith("$") and (
            is_sf(resolve(f[0], known) or "") or (len(f) > 1 and f[1] in SF_TOPICS))
        candidates = long_values + (org_values(f) if idx is not None or via_var else [])
        for value in candidates:
            real = resolve(value, known)
            if real != org:
                return "deny", ('This project (%s) works only with the org "%s", and "%s" points to "%s". Repeat the '
                                'command with a literal --target-org %s.' % (root, org, " ".join(f[:4]), value, org))
        if idx is None:
            if via_var:
                return "deny", ('"%s" may be sf through a variable: write the sf command directly so that the guard '
                                'can check the org.' % " ".join(f[:3]))
            continue
        f = f[idx:]
        words = []
        for x in f[1:]:
            if x.startswith("-"):
                break
            words.append(x)
        sub = " ".join(words)
        shown = " ".join(f[:4])
        if "--help" in f or "-h" in f:
            continue
        local = any(sub == lc or sub.startswith(lc + " ") or (lc.endswith(":") and sub.startswith(lc))
                    for lc in LOCAL_COMMANDS)
        if problem:
            if local:
                continue
            return "deny", ('%s in %s: fix it before running "%s", because without it the project\'s org is unknown.'
                            % (problem, root, shown))
        if sub.startswith("config set"):
            values = [x.split("=", 1)[1] for x in f if x.startswith("target-org=")]
            values += [f[i + 1] for i, x in enumerate(f) if x == "target-org" and i + 1 < len(f)]
            if any(v != org for v in values):
                return "deny", ('This project (%s) works only with the org "%s": do not change its target-org to '
                                'another one.' % (root, org))
            continue
        if sub.startswith("alias set") or sub.startswith("force:alias:set"):
            if any(x.split("=", 1)[0] == org for x in f if "=" in x) or org in f[f.index(words[-1]) + 1:]:
                return "deny", 'Do not redefine the alias "%s", which is the org of this project (%s).' % (org, root)
            continue
        hubs = [f[k + 1] for k, x in enumerate(f) if x == "--target-dev-hub" and k + 1 < len(f)]
        hubs += [x.split("=", 1)[1] for x in f if x.startswith("--target-dev-hub=")]
        if any(sub.startswith(c) for c in USE_DEV_HUB):  # elsewhere, -v is something else (--values in data create)
            hubs += [f[k + 1] for k, x in enumerate(f) if x == "-v" and k + 1 < len(f)]
        hub = str(conf.get("dev_hub") or "").strip()
        if not hubs and any(sub.startswith(c) for c in USE_DEV_HUB[:4]):
            local_hub = P.read_json(os.path.join(root, ".sf", "config.json"))[0].get("target-dev-hub")
            local_hub = str(local_hub or "").strip()
            if not hub or local_hub != hub:
                return "deny", ('"%s" would use the default dev hub, which may belong to another project. %s' % (
                    shown, "Repeat the command with --target-dev-hub %s." % hub if hub else
                    'Declare the POC\'s dev hub in "dev_hub" of sdd.config.json and pass it with --target-dev-hub.'))
        if any(h != hub for h in hubs):
            return "deny", ('"%s" uses the dev hub "%s", and this project (%s) %s. If the POC uses scratch orgs, put '
                            'its dev hub in "dev_hub" of sdd.config.json.'
                            % (shown, hubs[0], root, 'declares "%s"' % hub if hub else "declares none"))
        targets = org_values(f)
        others = [d for d in targets if resolve(d, known) != org]
        if others:
            return "deny", ('This project (%s) works only with the org "%s", and "%s" points to "%s". Repeat the '
                            'command with --target-org %s.' % (root, org, shown, others[0], org))
        if not targets and not local and P.local_target_org(root) != org:
            return "deny", ('"%s" touches an org and has no --target-org: the default org may belong to another '
                            'project. Repeat the command with --target-org %s.' % (shown, org))
        if any(sub.startswith(r) for r in RELEASE) and P.V.profile(method) != "light":
            asks.append("Publishing or activating an agent is the release gate: it needs the explicit OK of the "
                        "approver (%s)." % (method.get("approver") or "the project's approver"))
        elif sub.startswith("project deploy") and not any(x.startswith("--dry-run") for x in f) \
                and "validate" not in sub and str(method.get("autonomy") or "") == "strict":
            asks.append("With strict autonomy, every deployment waits for the approver's OK on the diff (%s)."
                        % (method.get("approver") or "the project's approver"))
    if asks:
        return "ask", " ".join(asks)
    return None, ""


def main():
    try:
        event = json.load(sys.stdin)
        command = (event.get("tool_input") or {}).get("command", "")
        decision, reason = decide(command, event.get("cwd") or os.getcwd())
    except Exception:  # a failure of the guard blocks nothing
        return 0
    if decision:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                                 "permissionDecisionReason": reason}}, ensure_ascii=False))
    return 0


def self_test():
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        poc = os.path.join(tmp, "poc")
        os.makedirs(os.path.join(poc, "force-app"))
        cfg = os.path.join(poc, "sdd.config.json")

        def write(data):
            with open(cfg, "w", encoding="utf-8") as fh:
                fh.write(data if isinstance(data, str) else json.dumps(data))
        # A 0.3.0 config, with Spanish keys and values: the aliases must read it as the English one.
        write({"org_alias": "poc-demo", "metodo": {"autonomia": "estricta", "aprobador": "Ana"}})
        inside, outside = os.path.join(poc, "force-app"), tmp
        os.makedirs(os.path.join(poc, "force-app", "..", "..", "other"), exist_ok=True)
        with open(os.path.join(tmp, "other", "sdd.config.json"), "w", encoding="utf-8") as fh:
            json.dump({"org_alias": "other-demo"}, fh)
        cases = [
            ("another org with -o", "sf project deploy start -o beta-demo --json", inside, "deny"),
            ("another org with --target-org=", "sf data query -q 'SELECT Id FROM Account' --target-org=beta-demo",
             inside, "deny"),
            ("another org in a compound command", "ls && sf org display --target-org beta-demo --json", inside, "deny"),
            ("sfdx with -u", "sfdx force:source:deploy -p force-app -u beta-demo", inside, "deny"),
            ("inside $(...)", "RES=$(sf project deploy start -o beta-demo --json)", inside, "deny"),
            ("backticks", "echo `sf org display -o beta-demo --json`", inside, "deny"),
            ("npx sf", "npx sf data query -q 'SELECT Id FROM Account' -o beta-demo", inside, "deny"),
            ("time and sudo", "time sudo sf apex run -f x.apex -o beta-demo", inside, "deny"),
            ("in parentheses", "(cd force-app && sf project deploy start -o beta-demo)", inside, "deny"),
            ("bash -c", "bash -c 'sf project deploy start --target-org beta-demo'", inside, "deny"),
            ("-o attached", "sf project deploy start -obeta-demo", inside, "deny"),
            ("repeated --target-org", "sf project deploy start --target-org poc-demo --target-org beta-demo", inside,
             "deny"),
            ("SF_TARGET_ORG in the command", "SF_TARGET_ORG=beta-demo sf project deploy start", inside, "deny"),
            ("export SF_TARGET_ORG", "export SF_TARGET_ORG=beta-demo && sf data query -q 'SELECT Id FROM User'", inside,
             "deny"),
            ("alias set of the project's alias", "sf alias set poc-demo=other@example.com", inside, "deny"),
            ("cd into the project from the parent folder", "cd poc && sf project deploy start -o beta-demo", tmp,
             "deny"),
            ("read without --target-org", "sf data query -q 'SELECT Id FROM Account' --json", inside, "deny"),
            ("deploy without --target-org", "sf project deploy start --source-dir force-app --json", inside, "deny"),
            ("change the local target-org to another", "sf config set target-org beta-demo", inside, "deny"),
            ("dry-run with its org", "sf project deploy start --dry-run --target-org poc-demo --json", inside, None),
            ("read with its org", "RES=$(sf data query -q 'SELECT Id FROM Account' -o poc-demo --json)", inside, None),
            ("deploy with its org, strict autonomy", "sf project deploy start --target-org poc-demo --json", inside,
             "ask"),
            ("publish with its org inside $(...)", "X=$(sf agent publish authoring-bundle --api-name A -o poc-demo)",
             inside, "ask"),
            ("local command without an org", "sf org list --json && sf --version && sf config get target-org", inside,
             None),
            ("login of its alias", "sf org login web --alias poc-demo", inside, None),
            ("not sf", "echo sf project deploy start -o beta-demo", inside, None),
            ("several lines with \\",
             "sf project deploy start \\\n  --source-dir force-app \\\n  --target-org beta-demo", inside, "deny"),
            ("delete over several lines", "sf data delete record \\\n -s Account -i 001 \\\n -o beta-demo", inside,
             "deny"),
            ("npx @salesforce/cli", "npx @salesforce/cli project deploy start -o beta-demo", inside, "deny"),
            ("sudo -u user", "sudo -u ana sf project deploy start -o beta-demo", inside, "deny"),
            ("xargs with a placeholder", "echo beta-demo | xargs -I{} sf project deploy start -o {}", inside, "deny"),
            ("undeclared dev hub", "sf org create scratch -f x.json --target-dev-hub other-hub -a s1", inside, "deny"),
            ("cd out of the project", "cd /tmp && sf project deploy start -o beta-demo", inside, "deny"),
            ("parentheses inside single quotes", "git commit -m 'fix (sf project deploy start -o beta-demo)'",
             inside, None),
            ("SOQL with parentheses", "sf data query -q \"SELECT Id FROM Account WHERE Id IN (SELECT AccountId FROM "
             "Contact)\" -o poc-demo --json", inside, None),
            ("$(...) inside double quotes", 'echo "$(sf org display -o beta-demo --json)"', inside, "deny"),
            ("help", "sf project deploy start --help", inside, None),
            ("for … do sf", "for i in 1 2; do sf project deploy start -o beta-demo; done", inside, "deny"),
            ("while … do sf", "while true; do sf data query -q 'SELECT Id FROM User' -o beta-demo; done", inside,
             "deny"),
            ("if … then sf", "if true; then sf apex run -f x.apex -o beta-demo; fi", inside, "deny"),
            ("if sf …", "if sf org display -o beta-demo --json; then echo ok; fi", inside, "deny"),
            ("! sf", "! sf project deploy start -o beta-demo", inside, "deny"),
            ("npx @salesforce/cli@latest", "npx @salesforce/cli@latest project deploy start -o beta-demo", inside,
             "deny"),
            ("$(true && sf …) in quotes", 'X="$(true && sf org display -o beta-demo)"', inside, "deny"),
            ("$(cd x; sf …) in quotes", 'X="$(cd force-app; sf org display -o beta-demo)"', inside, "deny"),
            ("shell alias or $S", "S=sf; $S project deploy start -o beta-demo", inside, "deny"),
            ("xargs -I{} with a placeholder, critical", "echo x | xargs -I{} sf project deploy start -o {}", inside,
             "deny"),
            ("$ORG resolved to the project's org", "ORG=poc-demo; sf data query -q 'SELECT Id FROM User' -o $ORG",
             inside, None),
            ("unresolved ${ORG}", "sf data query -q 'SELECT Id FROM User' -o ${ORG}", inside, "deny"),
            ("data create with -v (--values)", "sf data create record -s Account -v \"Name='Acme'\" -o poc-demo",
             inside, None),
            ("code-analyzer without an org", "sf code-analyzer run --workspace force-app", inside, None),
            ("project convert without an org", "sf project convert source -d mdapi", inside, None),
            ("another org's --target-org in a non-sf command", "my-script.sh --target-org beta-demo", inside, "deny"),
            ("variable that is not sf", "$PYTHON script.py -o out.json", inside, None),
            ("org in double quotes at the end", 'sf data query -q "SELECT Id FROM User" -o "poc-demo"', inside, None),
            ("${ORG} in double quotes", 'export ORG=poc-demo && sf data query -q "SELECT Id FROM User" -o "${ORG}"',
             inside, None),
            ("another org in double quotes", 'sf data query -q "SELECT Id FROM User" -o "beta-demo"', inside, "deny"),
            ("scratch without a dev hub", "sf org create scratch -f config/project-scratch-def.json -a s1", inside,
             "deny"),
            ("unknown variable with an sf topic", "$CLI project deploy start -o beta-demo", inside, "deny"),
            ("--dry-run=true", "sf project deploy start --dry-run=true -o poc-demo", inside, None),
            ("outside an sdd project", "sf project deploy start -o beta-demo", outside, None),
            ("from another project's session", "cd ../../other && sf project deploy start -o other-demo", inside,
             "deny"),
            # Heredocs, with an allow list: the body is left out only if it is data; every other body is still checked.
            ("heredoc to a file with activate",
             "cat > notes.md <<EOF\nsf agent activate --api-name A --target-org poc-demo\nEOF", inside, None),
            ("heredoc to a file with a deploy without -o",
             "cat <<'EOF' > notes.md\nsf project deploy start --source-dir force-app\nEOF", inside, None),
            ("heredoc <<- with tabs", "cat > n.md <<-EOF\n\tsf agent publish -o beta-demo\n\tEOF", inside, None),
            ("tee -a to a file", "tee -a status.md <<'EOF'\nsf agent activate -o poc-demo\nEOF", inside, None),
            ("heredoc to stdout", "cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF", inside, None),
            ("git commit -m \"$(cat <<'EOF')\"", "git commit -m \"$(cat <<'EOF'\nfix\n\nsf agent activate --api-name A "
             "--target-org poc-demo\nEOF\n)\"", inside, None),
            ("gh pr create --body \"$(cat <<'EOF')\"", "gh pr create --title t --body \"$(cat <<'EOF'\nsf project "
             "deploy start -o beta-demo\nEOF\n)\"", inside, None),
            ("command after the heredoc", "cat > n.md <<EOF\nsf agent activate\nEOF\nsf project deploy start -o "
             "beta-demo", inside, "deny"),
            ("command on the heredoc's line", "cat > n.md <<EOF && sf project deploy start -o beta-demo\nx\nEOF",
             inside, "deny"),
            ("two heredocs on one line", "cat <<A > a.md; cat <<B > b.md\nsf x\nA\nsf y\nB\nsf org display -o "
             "beta-demo", inside, "deny"),
            ("bash <<EOF", "bash <<EOF\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("bash -s <<EOF", "bash -s <<'EOF'\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("cat <<EOF | bash", "cat <<'EOF' | bash\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("cat <<EOF | sudo -u x bash", "cat <<'EOF' | sudo -u ana bash\nsf project deploy start -o beta-demo\nEOF",
             inside, "deny"),
            ("cat <<EOF \\ | bash on the next line", "cat <<'EOF' \\\n | bash\nsf project deploy start -o beta-demo\n"
             "EOF", inside, "deny"),
            ("cat <<EOF | tee >(bash)", "cat <<'EOF' | tee >(bash)\nsf project deploy start -o beta-demo\nEOF", inside,
             "deny"),
            ("cat <<EOF | xargs bash -c", "cat <<'EOF' | xargs -I{} bash -c {}\nsf project deploy start -o beta-demo\n"
             "EOF", inside, "deny"),
            ("source /dev/stdin", "source /dev/stdin <<'EOF'\nsf project deploy start -o beta-demo\nEOF", inside,
             "deny"),
            (". /dev/stdin", ". /dev/stdin <<'EOF'\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("while read; do $l", "while read -r l; do $l; done <<'EOF'\nsf project deploy start -o beta-demo\nEOF",
             inside, "deny"),
            ("eval $(cat <<EOF)", "eval $(cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n)", inside, "deny"),
            ("eval \"$(cat <<EOF)\"", "eval \"$(cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n)\"", inside,
             "deny"),
            ("echo \"$(cat <<EOF)\" | bash", "echo \"$(cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n)\" | "
             "bash", inside, "deny"),
            ("X=$(cat <<EOF); $X", "X=$(cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n)\n$X", inside,
             "deny"),
            ("$(cat <<EOF) as the command", "$(cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n)", inside,
             "deny"),
            ("git commit with an unquoted $(cat <<EOF)", "git commit -m $(cat <<'EOF'\nsf project deploy start -o "
             "beta-demo\nEOF\n)", inside, "deny"),
            ("heredoc to a .sh script", "cat > run.sh <<'EOF'\nsf project deploy start -o beta-demo\nEOF", inside,
             "deny"),
            ("heredoc to a file that is then run", "cat > run <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n"
             "bash run", inside, "deny"),
            ("heredoc to a file that is then made executable", "cat > run <<'EOF'\nsf project deploy start -o "
             "beta-demo\nEOF\nchmod +x run && ./run", inside, "deny"),
            ("heredoc to a file, then git add: git may run filters, the body is checked", "cat > notes.md <<'EOF'\n"
             "sf agent activate -o poc-demo\nEOF\ngit add notes.md", inside, "ask"),
            ("sudo tee <<EOF", "sudo tee n.md <<'EOF'\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("( cat <<EOF ) | bash", "(cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n) | bash", inside,
             "deny"),
            ("{ cat <<EOF; } | bash over lines", "{\ncat <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n} | bash",
             inside, "deny"),
            ("if … cat <<EOF … fi | bash", "if true; then cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF\nfi | "
             "bash", inside, "deny"),
            ("for … do cat <<EOF … done | sh", "for i in 1; do cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n"
             "done | sh", inside, "deny"),
            ("case statement", "case x in a) cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n;; esac", inside,
             "deny"),
            ("unclosed heredoc", "cat <<EOF\nsf project deploy start -o beta-demo", inside, "deny"),
            ("<< inside a comment", "echo x # <<EOF\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("<< inside single quotes", "echo '<<EOF'\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("<< inside double quotes", "echo \"<<EOF\"\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("arithmetic shift", "echo $((a<<b))\nsf project deploy start -o beta-demo", inside, "deny"),
            ("here-string", "cat <<< 'x'\nsf project deploy start -o beta-demo", inside, "deny"),
            # Review round 17: a file written by a heredoc and run in the same call (F-016), a process substitution
            # (F-017), the bash 3.2 delimiter followed by ) (F-018) and «case» in the text of a body (F-019).
            ("heredoc to a file, run on its line", "cat > /tmp/d <<'EOF' && bash /tmp/d\nsf project deploy start -o "
             "beta-demo\nEOF", inside, "deny"),
            ("heredoc to a file, timeout bash f", "cat > f <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n"
             "timeout 600 bash f", inside, "deny"),
            ("heredoc to a file, nohup bash f &", "cat > f <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n"
             "nohup bash f &", inside, "deny"),
            ("heredoc to a file, cat f | bash", "cat > f <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n"
             "cat f | bash", inside, "deny"),
            ("heredoc to a file, bash <(cat f)", "cat > f <<'EOF'\nsf project deploy start -o beta-demo\nEOF\n"
             "bash <(cat f)", inside, "deny"),
            ("heredoc to a Makefile, make", "cat > Makefile <<'EOF'\nd:\n\tsf project deploy start -o beta-demo\nEOF\n"
             "make d", inside, "deny"),
            ("heredoc to a hook, git commit", "cat > .husky/pre-commit <<'EOF'\nsf project deploy start -o "
             "beta-demo\nEOF\ngit commit -m x", inside, "deny"),
            ("heredoc to a file, git add and commit: the body is checked", "cat > notes.md <<'EOF'\nsf agent activate "
             "-o poc-demo\nEOF\ngit add notes.md && git commit -m notes", inside, "ask"),
            ("harmless commands around a heredoc", "mkdir -p docs && cat > docs/n.md <<'EOF'\nsf agent activate -o "
             "poc-demo\nEOF\nls docs", inside, None),
            ("tee >(bash) <<EOF", "tee >(bash) <<'EOF'\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("cat <<EOF > >(bash)", "cat <<'EOF' > >(bash)\nsf project deploy start -o beta-demo\nEOF", inside,
             "deny"),
            ("exec > >(bash), then cat <<EOF", "exec > >(bash)\ncat <<'EOF'\nsf project deploy start -o beta-demo\n"
             "EOF", inside, "deny"),
            ("coproc cat <<EOF", "coproc cat <<'EOF'\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("delimiter followed by ) in $( … )", "git commit -m \"$(cat <<'EOF'\nmsg\nEOF)\"\nsf project deploy "
             "start -o beta-demo\ncat <<'EOF'\nx\nEOF", inside, "deny"),
            ("«edge case» in a commit message", "git commit -m \"$(cat <<'EOF'\nfix an edge case\n\nsf agent "
             "activate -o poc-demo\nEOF\n)\"", inside, None),
            # Review round 17, second round: a comment with an apostrophe (F-020, F-021), any ) without its ( in a
            # text body inside $( … ) (F-018) and git or gh after a body written to a file.
            ("comment with an apostrophe after a harmless command", "cat > f <<'EOF'\nsf project deploy start -o "
             "beta-demo\nEOF\nls -l f  # check it's there\nbash f", inside, "deny"),
            ("comment with an apostrophe before sf", "# Deploy the project's metadata\nsf project deploy start -o "
             "beta-demo", inside, "deny"),
            ("comment with an apostrophe before activate", "# Activate the project's agent\nsf agent activate "
             "--api-name A --target-org poc-demo", inside, "ask"),
            ("escaped space before #", "echo a\\ #b; sf project deploy start -o beta-demo", inside, "deny"),
            ("comment after a harmless heredoc", "cat > notes.md <<'EOF'\nsf agent activate -o poc-demo\nEOF\n"
             "# it's written", inside, None),
            ("delimiter, a space and ) in $( … )", "git commit -m \"$(cat <<'EOF'\nmsg\nEOF )\"\nsf project deploy "
             "start -o beta-demo\ncat <<'EOF'\nx\nEOF", inside, "deny"),
            ("balanced parentheses in a commit message", "git commit -m \"$(cat <<'EOF'\nfix (F-016)\n\nsf agent "
             "activate -o poc-demo\nEOF\n)\"", inside, None),
            ("heredoc to a hook, gh pr create", "cat > .git/hooks/pre-push <<'EOF'\nsf project deploy start -o "
             "beta-demo\nEOF\ngh pr create --fill", inside, "deny"),
            ("ANSI-C quotes in the call", "cat > f <<'EOF'\nsf project deploy start -o beta-demo\nEOF\necho $'\\'' ; "
             "bash f ; echo \"'\"", inside, "deny"),
            # Review round 17, bounded verification: a body is read apart from the code, so its quotes cannot hide
            # what follows it (F-023, F-024); ANSI-C quotes are followed; continued lines keep their comments (F-022).
            ("an apostrophe in a body, then sf", "cat > status.md <<'EOF'\nToday's work\nEOF\nsf project deploy "
             "start -o beta-demo", inside, "deny"),
            ("an apostrophe in a body, then activate", "cat > status.md <<'EOF'\nToday's work\nEOF\nsf agent activate "
             "--api-name A --target-org poc-demo", inside, "ask"),
            ("comment with an apostrophe, a body with one, then sf", "ls  # it's fine\ncat > status.md <<'EOF'\n"
             "Today's work\nEOF\nsf project deploy start -o beta-demo", inside, "deny"),
            ("an apostrophe in a checked body, then sf", "bash <<'EOF'\necho it's\nEOF\nsf project deploy start -o "
             "beta-demo", inside, "deny"),
            ("a heredoc inside a bash body", "bash <<'O'\ncat > f <<'I'\nToday's\nI\nsf project deploy start -o "
             "beta-demo\nO", inside, "deny"),
            ("bash -c inside a bash body", "bash <<'EOF'\nbash -c 'sf project deploy start -o beta-demo'\nEOF", inside,
             "deny"),
            ("ANSI-C quotes, then sf", "echo $'it\\'s'; sf project deploy start -o beta-demo", inside, "deny"),
            ("comment ending in a backslash", "ls # a ; \\\nsf project deploy start -o beta-demo", inside, "deny"),
            ("a continued line, then #", "echo a\\\n#b; sf project deploy start -o beta-demo", inside, "deny"),
            # Review round 17, verification of the deep fix: the shell runs the $( … ) and backticks of an unquoted
            # body (F-025); <<< and $$' (F-026); heredocs inside a checked body, and each body in its place (F-027).
            ("$( … ) in an unquoted body", "cat > deploy-log.md <<EOF\nResult: $(sf project deploy start "
             "--target-org beta-demo)\nEOF", inside, "deny"),
            ("backticks in an unquoted body", "cat > n.md <<EOF\nUse `sf project deploy start -o beta-demo`\nEOF",
             inside, "deny"),
            ("$( … ) with activate in an unquoted commit message", "git commit -m \"$(cat <<EOF\nx $(sf agent "
             "activate --api-name A --target-org poc-demo)\nEOF\n)\"", inside, "ask"),
            ("an apostrophe before $( … ) in an unquoted body", "cat > n.md <<EOF\nToday's result: $(sf project "
             "deploy start -o beta-demo)\nEOF", inside, "deny"),
            ("# before $( … ) in an unquoted body", "cat > n.md <<EOF\n# $(sf project deploy start -o beta-demo)\n"
             "EOF", inside, "deny"),
            ("$( … ) in a quoted body is text", "cat > n.md <<'EOF'\nResult: $(sf project deploy start -o "
             "beta-demo)\nEOF", inside, None),
            ("variables in an unquoted body are text", "cat > n.md <<EOF\nIn $HOME as ${USER}\nsf agent activate -o "
             "poc-demo\nEOF", inside, None),
            ("<<< is not a heredoc", "cat <<< EOF\nsf project deploy start -o beta-demo\nEOF", inside, "deny"),
            ("$$'…' are normal quotes", "echo $$'a\\' ; sf project deploy start -o beta-demo ; echo 'x'", inside,
             "deny"),
            ("a text heredoc inside a bash body, run outside", "bash <<'O'\ncat > /tmp/x <<'I'\nsf project deploy "
             "start -o beta-demo\nI\nO\nbash /tmp/x", inside, "deny"),
            ("an assignment after the heredoc", "bash <<'EOF'\nsf project deploy start -o $ORG\nEOF\nORG=poc-demo",
             inside, "deny"),
            ("a cd after the heredoc", "bash <<'EOF'\nsf project deploy start --target-org poc-demo\nEOF\n"
             "cd ../../other", inside, "ask"),
        ]
        for name, command, cwd, expected in cases:
            got = decide(command, cwd)[0]
            if got != expected:
                failures.append("%s: %r (expected %r)" % (name, got, expected))
        os.makedirs(os.path.join(poc, ".sf"))
        with open(os.path.join(poc, ".sf", "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"target-org": "poc-demo"}, fh)
        if decide("sf apex run --file x.apex", inside)[0] is not None:
            failures.append("with the project's local target-org, a command without -o is denied")
        write({"org_alias": "poc-demo", "metodo": {"autonomia": "critico"}})
        if decide("sf project deploy start --target-org poc-demo", inside)[0] is not None:
            failures.append("with autonomy critico, a deploy to its org asks for confirmation")
        # CA-VOC-01.4: English keys and values decide the same as the 0.3.0 ones
        for method, expected in (({"autonomy": "strict", "approver": "Ana"}, "ask"), ({"autonomy": "critical"}, None)):
            write({"org_alias": "poc-demo", "method": method})
            d = decide("sf project deploy start --target-org poc-demo", inside)
            if d[0] != expected or (expected and "Ana" not in d[1]):
                failures.append("with method %r, a deploy to its org gives %r (expected %r)" % (method, d[0], expected))
        # Review round 12, F-001: a 0.3.0 config that gains an English «method» keeps its «metodo» values
        write({"org_alias": "poc-demo", "metodo": {"autonomia": "estricta", "aprobador": "Ana"},
               "method": {"language": "es"}})
        d = decide("sf project deploy start --target-org poc-demo", inside)
        if d[0] != "ask" or "Ana" not in d[1]:
            failures.append("with «metodo» (strict) plus an English «method», a deploy gives %r, not ask (F-001)" % d[0])
        # CA-LIG-01.3 and 01.4: in light, publish, activate and deploy to its org do not ask; another org is still denied
        write({"org_alias": "poc-demo", "metodo": {"perfil": "ligero", "autonomia": "estricta"}})
        for command, expected in (("sf agent publish authoring-bundle --api-name A --target-org poc-demo --json", None),
                                  ("sf agent activate --api-name A --target-org poc-demo --json", None),
                                  ("sf project deploy start --source-dir force-app --target-org poc-demo --json", None),
                                  ("sf agent publish authoring-bundle --api-name A --target-org beta-demo", "deny"),
                                  ("sf project deploy start --source-dir force-app -o beta-demo --json", "deny")):
            got = decide(command, inside)[0]
            if got != expected:
                failures.append("light: %r gives %r (expected %r)" % (command, got, expected))
        write({"org_alias": "poc-demo", "method": {"profile": "full", "autonomy": "critical"}})
        if decide("sf agent activate --api-name A --target-org poc-demo", inside)[0] != "ask":
            failures.append("full: activate in its org does not ask (CA-LIG-01.3)")
        write("{ not json")
        if decide("sf data query -q 'SELECT Id FROM User' -o poc-demo", inside)[0] != "deny":
            failures.append("with a corrupt sdd.config.json, a command that touches an org is not denied")
        if decide("sf org list", inside)[0] is not None:
            failures.append("with a corrupt sdd.config.json, a local command is denied")
    for f in failures:
        print("FAIL:", f)
    print("self-test: %s" % ("OK" if not failures else "%d failures" % len(failures)))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(self_test() if "--self-test" in P.argv(sys.argv[1:]) else main())
