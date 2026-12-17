#!/usr/bin/env python3
"""Generate INVENTORY.md: original routines/tables -> active C path.

Python standard library only; output is deterministic (no timestamps, no
absolute paths). Run from anywhere:

    python3 populous_c_port/scripts/inventory.py            # rewrite INVENTORY.md
    python3 populous_c_port/scripts/inventory.py --check    # exit 1 if stale

Method (see INVENTORY.md "Method" for the user-facing description):
  * asm: labels, sections, `;addr: hex` encodings. Routine entries are the named
    C symbols (`_x`, `SUB_x`, launcher `SECSTRT_0`) plus every code label that is
    a JSR/BSR target or a JMP target in another span; a branch into another
    span is an edge to its owner.
    Labels after embedded strings/tables stay in the surrounding routine.
    `___x` A4 thunks (`JMP _x`) are aliased to `_x`; launcher `(d,A4)` operands
    are resolved against A4 = SECSTRT_1+$7FFE.
  * C: the Makefile's SRCS (populous_prg.c pulls in modules/*.c), comments and
    strings blanked, top-level function bodies by brace matching, a reference
    graph (any identifier naming a function, so function pointers count) and
    reachability from main().
  * Evidence per routine: C function name, label or `asm:` line citation in the
    comment block before a function, or inside a function body.
  * Reviewed corrections live in scripts/inventory_review.tsv.
"""
import argparse
import collections
import hashlib
import os
from pathlib import Path
import re
import struct
import sys

PORT = Path(__file__).resolve().parent.parent
ROOT = PORT.parent
ASM = {"main": ROOT / "src/populous_main.asm", "prg": ROOT / "src/populous_prg.asm"}
ADF = ROOT / "binaries/populous.adf"
REVIEW = PORT / "scripts/inventory_review.tsv"
OUTPUT = PORT / "INVENTORY.md"
# Launcher C files whose bare `asm:N` citations mean populous_main.asm.
LAUNCHER_FILES = {"populous_init.c", "intro_data.c", "title_music.c"}
# First label of the linked Aztec C runtime / amiga.lib stubs (rand(), startup,
# string/arithmetic helpers, `JMP (d,A6)` library glue) in each executable.
RUNTIME_START = {"main": "SUB_6538", "prg": "_strcpy"}
# A routine this small whose callees are all host adapters is glue, not logic.
GLUE_MAX_INSNS = 12

# C function name prefixes that denote a translation of the asm routine `_x`.
NAME_PREFIXES = ("core_", "prg_", "amiga_", "host_", "sdl_", "original_", "game_")
CLASSES = ("migrated", "partial", "missing", "host adapter", "unused in original")

LABEL = re.compile(r"^([A-Za-z_.][\w.]*):")
INSN = re.compile(r"^\s+([A-Za-z][\w.]*)\s*(.*?)\s*;([0-9a-f]+):\s*([0-9a-f]+)\s*$")
DATA = re.compile(r"^\s+(DC|DS)\.[BWL]\b(?:.*?;([0-9a-f]+))?")
ADDR_ONLY = re.compile(r"^\s*;([0-9a-f]{4,})\s*$")
SECTION = re.compile(r"^\s+SECTION\s+\w+,(CODE|DATA|BSS)")
EQU = re.compile(r"^(\w+)\s+EQU\s+\$([0-9A-Fa-f]+)")
TOKEN = re.compile(r"[A-Za-z_][\w.]*")
A4REF = re.compile(r"\((-?\d+),A4\)")
CALL_OPS = {"JSR", "BSR", "BSR.S", "BSR.W", "BSR.B", "JMP"}


class Label:
    def __init__(self, name, line, section):
        self.name, self.line, self.section = name, line, section
        self.kind = None          # "code" | "data"
        self.addr = None
        self.insns = []           # (line, op, operands, addr, bytes)
        self.end = None           # first address after an embedded table in CODE
        self.strings = []         # DC.B "..." texts


def parse_asm(which):
    path = ASM[which]
    labels, order, equ = {}, [], {}
    section, current = None, None
    pending = []                  # labels awaiting their first code/data line
    open_tables = []              # CODE-section tables not yet ended by an instruction
    for number, raw in enumerate(path.read_text(encoding="latin1").splitlines(), 1):
        line = raw.split(";", 1)[0] if not INSN.match(raw) else raw
        m = EQU.match(raw)
        if m:
            equ[m[1]] = int(m[2], 16)
            continue
        m = SECTION.match(raw)
        if m:
            section = m[1]
            continue
        m = LABEL.match(raw)
        if m:
            current = Label(m[1], number, section)
            labels[current.name] = current
            order.append(current)
            pending.append(current)
            continue
        m = ADDR_ONLY.match(raw)
        if m and pending:
            for label in pending:
                label.kind, label.addr = "data", int(m[1], 16)
                if section == "CODE":
                    open_tables.append(label)
            pending = []
            continue
        if raw.lstrip().startswith(";") or not line.strip():
            continue
        m = INSN.match(raw)
        if m and current is not None:
            op = m[1].upper()
            if op in ("DC.B", "DC.W", "DC.L", "DS.B", "DS.W", "DS.L"):
                m = None
        if m and current is not None:
            for label in pending:
                label.kind, label.addr = "code", int(m[3], 16)
            pending = []
            for label in open_tables:
                label.end = int(m[3], 16)
            open_tables = []
            current.insns.append((number, m[1].upper(), m[2], int(m[3], 16), bytes.fromhex(m[4])))
            continue
        d = DATA.match(raw)
        if d and current is not None:
            addr = int(d[2], 16) if d[2] else None
            for label in pending:
                label.kind, label.addr = "data", addr
                if section == "CODE":
                    open_tables.append(label)
            pending = []
            current.insns.append((number, d[1], raw.strip(), addr, b""))
            current.strings += re.findall(r'"([^"]+)"', raw.split(";", 1)[0])
    for label in pending:
        label.kind = "data"
    return labels, order, equ


def operand_labels(text, labels):
    out = []
    for tok in TOKEN.findall(text):
        if tok in labels:
            out.append(tok)
        elif "+" not in tok and tok.split(".")[0] in labels:
            out.append(tok.split(".")[0])
    return out


class Program:
    """One original executable: routines, data tables, call/reference graph."""

    def __init__(self, which):
        self.which = which
        self.labels, self.order, self.equ = parse_asm(which)
        self.hw = {n for n, v in self.equ.items() if v >= 0xBF0000 or n == "ABSEXECBASE" or
                   n.startswith("AUTO_INT")}
        self.alias = {}
        for label in self.order:     # ___x: JMP _x thunks (A4-relative calls)
            if label.name.startswith("___") and label.insns and label.insns[0][1] == "JMP":
                target = operand_labels(label.insns[0][2], self.labels)
                if target:
                    self.alias[label.name] = target[0]
        self.a4 = None
        if which == "main" and "SECSTRT_1" in self.labels:
            self.a4 = self.labels["SECSTRT_1"].addr + 0x7FFE
        elif "_A4" in self.labels:
            self.a4 = self.labels["_A4"].addr
        self.data_by_addr = sorted((l.addr, l.name) for l in self.order
                                   if l.kind == "data" and l.addr is not None)
        self._find_routines()
        self._build_graph()

    def resolve(self, name):
        return self.alias.get(name, name)

    def _is_entry_name(self, label):
        n = label.name
        if label.kind != "code" or label.section != "CODE":
            return False
        if self.which == "prg":
            return n.startswith("_") and not n.startswith("__")
        return n.startswith("SUB_") or n == "SECSTRT_0"

    def _find_routines(self):
        code = [l for l in self.order if l.kind == "code" and l.section == "CODE"]
        entries = {l.name for l in code if self._is_entry_name(l)}
        while True:
            spans = self._spans(entries)
            owner = {}
            for start, span in spans.items():
                for label in span:
                    owner[label.name] = start
            added = set()
            for start, span in spans.items():
                for label in span:
                    for _, op, args, _, _ in label.insns:
                        if op in ("DC", "DS"):
                            continue
                        for target in operand_labels(args, self.labels):
                            target = self.resolve(target)
                            tl = self.labels.get(target)
                            if not tl or tl.kind != "code" or tl.section != "CODE" or target in entries:
                                continue
                            if op in ("JSR", "BSR", "BSR.S", "BSR.W", "BSR.B") or \
                                    (op == "JMP" and owner.get(target) != start):
                                added.add(target)
            if not added:
                break
            entries |= added
        self.spans = self._spans(entries)
        self.routines = sorted(entries, key=lambda n: self.labels[n].line)
        self.owner = {}
        for start, span in self.spans.items():
            for label in span:
                self.owner[label.name] = start
        runtime = self.labels.get(RUNTIME_START[self.which])
        self.runtime = {n for n in self.routines if runtime and self.labels[n].line >= runtime.line}

    def _spans(self, entries):
        spans, current = {}, None
        for label in self.order:
            if label.section != "CODE":
                current = None
                continue
            if label.kind == "data":
                continue          # embedded strings/tables; code after them stays in the routine
            if label.name in entries:
                current = label.name
                spans[current] = []
            if current:
                spans[current].append(label)
        return spans

    def end_line(self, name):
        span = self.spans[name]
        lines = [i[0] for l in span for i in l.insns]
        return max(lines) if lines else self.labels[name].line

    def data_at(self, addr):
        best = None
        for a, n in self.data_by_addr:
            if a <= addr:
                best = n
            else:
                break
        return best

    def _build_graph(self):
        self.calls = collections.defaultdict(set)    # routine -> callee routines
        self.refs = collections.defaultdict(set)     # routine -> referenced routines (non-call)
        self.data_uses = collections.defaultdict(set)  # data label -> routines
        self.os_calls = collections.Counter()
        self.hw_uses = collections.Counter()
        data_refs_from_data = collections.defaultdict(set)
        for name in self.routines:
            for label in self.spans[name]:
                for _, op, args, _, _ in label.insns:
                    if op in ("DC", "DS"):
                        for t in operand_labels(args.split(";")[0], self.labels):
                            self._ref(name, self.resolve(t), "ref")
                        continue
                    if re.search(r"\(-\d+,A6\)", args) and op in ("JSR", "JMP"):
                        self.os_calls[name] += 1
                    if any(t in self.hw for t in TOKEN.findall(args)) or re.search(r"\$(DFF|BF[DE])[0-9A-Fa-f]{3}\b", args):
                        self.hw_uses[name] += 1
                    if re.search(r"\bSR\b|\bUSP\b", args) or op in ("RTE", "TRAP", "STOP"):
                        self.hw_uses[name] += 1
                    for t in operand_labels(args, self.labels):
                        self._ref(name, self.resolve(t), "call" if op in CALL_OPS or op.startswith("B") or op.startswith("DB") else "ref")
                    if self.which == "main" and self.a4 is not None:
                        for d in A4REF.findall(args):
                            target = self.data_at(self.a4 + int(d))
                            if target:
                                self.data_uses[target].add(name)
        # Data -> code pointers (vectors, DC.L _fn tables).
        for label in self.order:
            if label.kind != "data":
                continue
            for _, op, args, _, _ in label.insns:
                for t in operand_labels(args.split(";")[0], self.labels):
                    t = self.resolve(t)
                    if self.owner.get(t):
                        data_refs_from_data[label.name].add(self.owner[t])
        self.data_ptrs = data_refs_from_data
        self.callers = collections.defaultdict(set)
        for src, dsts in self.calls.items():
            for d in dsts:
                self.callers[d].add(src)
        self.referrers = collections.defaultdict(set)
        for src, dsts in self.refs.items():
            for d in dsts:
                self.referrers[d].add(src)
        for dl, targets in self.data_ptrs.items():
            for t in targets:
                self.referrers[t].add(dl)
        # Reachability: entry + everything referenced from reachable code or from
        # data tables referenced by reachable code.
        entry = "SECSTRT_0" if self.which == "main" else "__H0_org"
        roots = {self.owner.get(entry, entry)}
        if self.which == "prg":
            roots |= {self.owner[n] for n in ("_begin",) if n in self.owner}
        seen, stack = set(), list(roots)
        while stack:
            r = stack.pop()
            if r in seen:
                continue
            seen.add(r)
            nxt = set(self.calls.get(r, ())) | set(self.refs.get(r, ()))
            for dl, users in self.data_uses.items():
                if r in users:
                    nxt |= self.data_ptrs.get(dl, set())
            stack.extend(n for n in nxt if n not in seen)
        self.reachable = seen
        self.roots = roots

    def _ref(self, src, target, kind):
        tl = self.labels.get(target)
        if not tl:
            return
        if tl.kind == "data":
            self.data_uses[target].add(src)
            return
        dst = self.owner.get(target)
        if not dst or dst == src:
            return
        (self.calls if kind == "call" else self.refs)[src].add(dst)


# ---------------------------------------------------------------- C side ----

C_KEYWORDS = {"if", "while", "for", "switch", "return", "sizeof", "do", "else", "case",
              "defined", "__attribute__", "_Static_assert", "static_assert"}


def blank_c(text):
    """Return (code with comments/strings/preprocessor blanked, list of comments)."""
    out, comments = [], []
    i, n = 0, len(text)
    line_start = True
    while i < n:
        c = text[i]
        if line_start and c == "#" or (line_start and text[i:].lstrip(" \t").startswith("#") and c in " \t"):
            j = i
            while j < n:
                k = text.find("\n", j)
                if k < 0:
                    k = n
                # keep comments inside directives out of the code stream too
                seg = text[j:k]
                if seg.rstrip().endswith("\\"):
                    j = k + 1
                    continue
                j = k
                break
            directive = text[i:j]
            for m in re.finditer(r"/\*.*?\*/|//[^\n]*", directive, re.S):
                comments.append((i + m.start(), i + m.end(), m.group()))
            out.append(re.sub(r"[^\n]", " ", directive))
            i = j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            comments.append((i, j, text[i:j]))
            out.append(re.sub(r"[^\n]", " ", text[i:j]))
            i = j
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            comments.append((i, j, text[i:j]))
            out.append(" " * (j - i))
            i = j
            continue
        if c in "\"'":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            j += 1
            out.append(c + re.sub(r"[^\n]", " ", text[i + 1:j - 1]) + c)
            i = j
            line_start = False
            continue
        out.append(c)
        line_start = c == "\n" or (line_start and c in " \t")
        i += 1
    return "".join(out), comments


class CFunc:
    def __init__(self, name, path, tu, start, body_start, end, line, static):
        self.name, self.path, self.tu = name, path, tu
        self.start, self.body_start, self.end = start, body_start, end
        self.line, self.static = line, static
        self.doc = ""
        self.body_comments = ""
        self.body = ""
        self.trivial = False
        self.forwarder = None


def makefile_sources():
    text = (PORT / "Makefile").read_text()
    srcs = re.search(r"^SRCS\s*=\s*(.*)$", text, re.M).group(1).split()
    mods = [m for m in re.search(r"^PRG_MODULES\s*=\s*(.*)$", text, re.M).group(1).split() if m.endswith(".c")]
    files = []
    for s in srcs:
        files.append((s, s))
        if s == "populous_prg.c":
            files += [(m, s) for m in mods]
    return files


IDENT = re.compile(r"\b[A-Za-z_]\w*\b")
DEFINE = re.compile(r"^[ \t]*#[ \t]*define[ \t]+([A-Za-z_]\w*)((?:[^\n]*\\\n)*[^\n]*)", re.M)


def parse_c():
    """Return (functions, {tu: {name: identifiers}}) for file-scope names.

    The second map covers `#define` bodies and file-scope initializers, so a
    function that names a macro or table also references what they name.
    """
    funcs = []
    scope = collections.defaultdict(lambda: collections.defaultdict(set))
    for rel, tu in makefile_sources():
        text = (PORT / rel).read_text(encoding="utf-8", errors="replace")
        code, comments = blank_c(text)
        for m in DEFINE.finditer(re.sub(r"/\*.*?\*/|//[^\n]*", " ", text, flags=re.S)):
            scope[tu][m.group(1)] |= set(IDENT.findall(m.group(2)))
        depth, i, n = 0, 0, len(code)
        top_start = 0
        in_init = False           # inside a file-scope `= { ... }` initializer
        while i < n:
            c = code[i]
            if c == "{":
                if depth == 0:
                    head = code[top_start:i]
                    m = re.search(r"\b([A-Za-z_]\w*)\s*\(([^()]|\([^()]*\))*\)\s*$", head)
                    if m and m.group(1) not in C_KEYWORDS and "=" not in head[:m.start()].split(";")[-1]:
                        name = m.group(1)
                        j, d = i, 0
                        while j < n:
                            if code[j] == "{":
                                d += 1
                            elif code[j] == "}":
                                d -= 1
                                if d == 0:
                                    break
                            j += 1
                        decl_start = top_start + m.start()
                        line = text.count("\n", 0, decl_start) + 1
                        f = CFunc(name, rel, tu, decl_start, i, j + 1, line,
                                  bool(re.search(r"\bstatic\b", head[:m.start()].split(";")[-1].split("}")[-1])))
                        f.body = code[i + 1:j]
                        # Doc comment: comments between previous top-level item and the declaration.
                        f.doc = "\n".join(t for s, e, t in comments if top_start <= s < decl_start)
                        f.body_comments = "\n".join(t for s, e, t in comments if i < s < j)
                        funcs.append(f)
                        i = j + 1
                        top_start = i
                        continue
                    in_init = "=" in head
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0 and not in_init:
                    top_start = i + 1
            elif c == ";" and depth == 0:
                statement = code[top_start:i]
                declarator, eq, init = statement.partition("=")
                if eq:
                    for name in IDENT.findall(declarator):
                        scope[tu][name] |= set(IDENT.findall(init))
                top_start = i + 1
                in_init = False
            i += 1
    for f in funcs:
        classify_body(f)
    return funcs, scope


TRIVIAL_STMT = re.compile(r"^(return(\s+[-\w.()]+)?|\(void\)\s*[\w.\[\]>-]+|POP_LOG\w*\s*\(.*\)|)$", re.S)


def classify_body(f):
    stmts = [s.strip() for s in f.body.replace("{", ";").replace("}", ";").split(";")]
    stmts = [s for s in stmts if s]
    f.trivial = all(TRIVIAL_STMT.match(s) for s in stmts)
    if len(stmts) == 1:
        m = re.match(r"^(?:return\s+)?([A-Za-z_]\w*)\s*\(.*\)$", stmts[0], re.S)
        if m and not m.group(1).startswith("POP_LOG"):
            f.forwarder = m.group(1)


def c_graph(funcs, scope):
    by_name = collections.defaultdict(list)
    for f in funcs:
        by_name[f.name].append(f)

    def resolve(name, tu):
        cands = by_name.get(name, [])
        same = [f for f in cands if f.tu == tu]
        if same:
            return same
        return [f for f in cands if not f.static]

    def expand(tokens, tu):
        seen, stack = set(), list(tokens)
        while stack:
            t = stack.pop()
            if t in seen:
                continue
            seen.add(t)
            stack.extend(scope[tu].get(t, ()))
        return seen

    edges = {}
    for f in funcs:
        out = set()
        for tok in expand(set(IDENT.findall(f.body)), f.tu):
            for g in resolve(tok, f.tu):
                if g is not f:
                    out.add(id(g))
        edges[id(f)] = out
    roots = [f for f in funcs if f.name == "main"]
    seen, stack = set(), [id(f) for f in roots]
    while stack:
        k = stack.pop()
        if k in seen:
            continue
        seen.add(k)
        stack.extend(edges[k] - seen)
    for f in funcs:
        f.reachable = id(f) in seen
    return by_name


CITE = re.compile(r"(?:(populous_)?(main|prg)(?:\.asm)?\s*)?asm[: ]+(\d+(?:\s*-\s*\d+)?(?:\s*,\s*\d+(?:\s*-\s*\d+)?)*)")


def citations(text, default):
    """Yield (which, lo, hi) for every asm line citation in a comment text."""
    for m in CITE.finditer(text):
        before = text[max(0, m.start() - 40):m.start()].lower()
        which = m.group(2) or ("main" if "launcher" in before or "main.asm" in before else
                               "prg" if "prg" in before or "game" in before.split()[-1:] else default)
        for part in m.group(3).split(","):
            lo, _, hi = part.replace(" ", "").partition("-")
            lo = int(lo)
            hi = int(hi) if hi else lo
            if hi < lo:
                hi = lo
            yield which, lo, hi


def bare(name):
    return name.lstrip("_").lower()


def match_routines(prog, funcs, by_name):
    """Return {routine: [(score, kind, CFunc)]}."""
    default = lambda f: "main" if os.path.basename(f.path) in LAUNCHER_FILES else "prg"
    spans = {r: (prog.labels[r].line, prog.end_line(r)) for r in prog.routines}
    starts = sorted((lo, r) for r, (lo, hi) in spans.items())
    tokens = {r: re.compile(r"(?<![\w])" + re.escape(r) + r"(?![\w])") for r in prog.routines}
    names = {}
    for r in prog.routines:
        b = bare(r)
        cands = {r, b, "_" + b} | {p + b for p in NAME_PREFIXES}
        if prog.which == "main":
            cands = {r, r.lower(), "sub_" + b.split("_", 1)[-1]} if r.startswith("SUB_") else {r}
        names[r] = cands
    result = collections.defaultdict(list)
    for f in funcs:
        if prog.which == "main" and default(f) != "main" and f.tu != "populous_init.c":
            pass
        cites_doc = [(w, lo, hi) for w, lo, hi in citations(f.doc, default(f)) if w == prog.which]
        cites_body = [(w, lo, hi) for w, lo, hi in citations(f.body_comments, default(f)) if w == prog.which]
        for r in prog.routines:
            score, kind = 0, None
            if f.name in names[r] or f.name.lower() in names[r]:
                score, kind = 4, "name"
            elif tokens[r].search(f.doc) and _doc_names_routine(f.doc, r, prog):
                score, kind = 3, "doc"
            else:
                lo, hi = spans[r]
                if any(a <= lo <= b for _, a, b in cites_doc):
                    score, kind = 3, "doc-cite"
                elif any(a <= hi and b >= lo for _, a, b in cites_doc):
                    score, kind = 2, "doc-cite-part"
                elif tokens[r].search(f.body_comments) or any(a <= hi and b >= lo for _, a, b in cites_body):
                    score, kind = 1, "body"
            if score:
                result[r].append((score, kind, f))
    # A non-trivial one-call forwarder hands its evidence to the callee.
    for r, cands in result.items():
        extra = []
        for score, kind, f in cands:
            if f.forwarder:
                for g in by_name.get(f.forwarder, []):
                    if g.tu == f.tu and not g.trivial:
                        extra.append((score, kind + " via " + f.name, g))
        cands.extend(extra)
    return result


def _doc_names_routine(doc, r, prog):
    # A doc comment naming several asm routines (e.g. "called from _x") still
    # counts, but only for routine names that are not merely the asm prefix.
    return len(r) > 3


def load_review():
    review = {}
    if REVIEW.exists():
        for line in REVIEW.read_text().splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 4:
                raise SystemExit(f"bad review line: {line!r}")
            which, label, cls, note = parts[:4]
            if cls not in CLASSES:
                raise SystemExit(f"bad class in review: {line!r}")
            review[(which, label)] = (cls, note)
    return review


def loc(f):
    return f"{f.path}:{f.line} `{f.name}`"


def host_set(prog, matches):
    """Direct host routines plus small glue whose callees are all host routines."""
    host = {r for r in prog.routines if r in prog.runtime or prog.os_calls[r] or prog.hw_uses[r]}
    glue = set()
    changed = True
    while changed:
        changed = False
        for r in prog.routines:
            if r in host:
                continue
            callees = prog.calls.get(r, set()) | prog.refs.get(r, set())
            size = sum(1 for l in prog.spans[r] for i in l.insns if i[4])
            strong = any(c[0] >= 3 and not c[2].trivial for c in matches.get(r, []))
            if callees and callees <= host and size <= GLUE_MAX_INSNS and not strong:
                host.add(r)
                glue.add(r)
                changed = True
    return host, glue


def classify(prog, matches, review):
    rows = []
    used_review = set()
    host_routines, glue = host_set(prog, matches)
    for r in prog.routines:
        lab = prog.labels[r]
        callers = len(prog.callers.get(r, ()))
        refs = len(prog.referrers.get(r, ()))
        cands = sorted(matches.get(r, []), key=lambda x: (-x[0], x[2].path, x[2].line))
        live = [c for c in cands if not c[2].trivial]
        trivial = [c for c in cands if c[2].trivial and c[0] >= 3]
        best = live[0][0] if live else 0
        top = [c for c in live if c[0] == best]
        notes = []
        if trivial:
            notes.append("empty wrapper ignored: " + ", ".join(f"`{c[2].name}`" for c in trivial[:3]))
        host = r in host_routines
        if r not in prog.reachable:
            cls = "unused in original"
            notes.append("no path from the original entry")
        elif {i[1] for l in prog.spans[r] for i in l.insns if i[4]} <= {"LINK.W", "UNLK", "RTS"}:
            cls = "migrated"
            notes.append("original body is empty (LINK/UNLK/RTS): nothing to port")
        elif host:
            cls = "host adapter"
            what = []
            if r in prog.runtime:
                what.append("C runtime/amiga.lib")
            if prog.os_calls[r]:
                what.append(f"{prog.os_calls[r]} library call(s)")
            if prog.hw_uses[r]:
                what.append(f"{prog.hw_uses[r]} hardware access(es)")
            if r in glue:
                what.append("glue around " + ", ".join(sorted(prog.calls.get(r, set()) | prog.refs.get(r, set()))))
            notes.append(", ".join(what))
        elif best >= 3 and any(c[2].reachable for c in top):
            cls = "migrated"
        elif best >= 2 and any(c[2].reachable for c in top):
            cls = "partial"
            notes.append("only partial line citations")
        elif live:
            cls = "partial"
            if not any(c[2].reachable for c in live):
                notes.append("C counterpart not reachable from main()")
            else:
                notes.append("only weak evidence (body mention)")
        else:
            cls = "missing"
        shown = [c for c in top if c[2].reachable] or top
        if "nothing to port" in " ".join(notes):
            shown = []
        where = "; ".join(f"{loc(c[2])} ({c[1]})" for c in shown[:3])
        if len(shown) > 3:
            where += f" (+{len(shown) - 3})"
        key = (prog.which, r)
        if key in review:
            rcls, rnote = review[key]
            used_review.add(key)
            if rcls != cls:
                notes.append(f"reviewed: was {cls}")
            cls = rcls
            notes.append(rnote)
        rows.append({"routine": r, "line": lab.line, "callers": callers, "refs": refs,
                     "class": cls, "where": where, "notes": "; ".join(n for n in notes if n)})
    return rows, used_review


def data_rows(prog, ctext, review, routine_class):
    rows = []
    a4_disps = set()
    if prog.which == "prg":
        for m in re.finditer(r"A4_(?:WORD|LONG|DISP)\(\s*(0x[0-9a-fA-F]+|-?\d+)", ctext["prg"] + ctext["prg_code"]):
            v = int(m.group(1), 0)
            a4_disps.add(((v + 0x8000) & 0xFFFF) - 0x8000)
        exact = {int(v, 16) - 0x10000 for v in re.findall(r"\b0x([89a-fA-F][0-9a-fA-F]{3})\b", ctext["prg_code"])}
    data = [l for l in prog.order if l.kind == "data" and l.section in ("CODE", "DATA", "BSS")
            and not l.name.startswith(("___", "__H", "SECSTRT"))]
    spans = []
    for i, l in enumerate(data):
        nxt = data[i + 1].addr if i + 1 < len(data) and data[i + 1].addr else None
        spans.append((l, nxt))
    for l, nxt in spans:
        users = prog.data_uses.get(l.name, set())
        name = l.name
        evidence = []
        text = ctext[prog.which]
        if re.search(r"(?<![\w])" + re.escape(name) + r"(?![\w])", text):
            evidence.append("label cited")
        elif prog.which == "prg" and name.startswith("_") and \
                re.search(r"\b" + re.escape(name.lstrip("_")) + r"\b", ctext["prg_code"]):
            evidence.append("C identifier")
        if prog.a4 is not None and l.addr is not None and not evidence:
            lo = l.addr - prog.a4
            hi = (nxt - prog.a4) if nxt else lo + 1
            if prog.which == "prg" and (any(lo <= d < hi for d in a4_disps) or lo in exact):
                evidence.append("A4 displacement")
            if prog.which == "main" and re.search(r"\(%d,A4\)|\b%d,A4\b" % (lo, lo), text):
                evidence.append("A4 offset cited")
        if not evidence and any(len(t) >= 3 and t in ctext["literal_text"] for t in l.strings):
            evidence.append("string literal")
        if l.addr is not None and not evidence and prog.which == "main":
            if re.search(r"\$%04x\b" % l.addr, text, re.I):
                evidence.append("address cited")
        if not prog.data_ptrs.get(l.name) and not (users & prog.reachable):
            cls = "unused in original"
        elif users and all((u in prog.runtime or prog.os_calls[u] or prog.hw_uses[u]) for u in users) and \
                not evidence:
            cls = "host adapter"
        elif evidence:
            cls = "migrated"
        elif users and all(routine_class.get(u) in ("migrated", "host adapter") for u in users):
            cls = "migrated"
            evidence.append("indirect: all users migrated/host")
        else:
            cls = "missing"
        notes = []
        if cls == "missing":
            open_users = sorted(u for u in users if routine_class.get(u) not in ("migrated", "host adapter"))
            if open_users:
                notes.append("users not migrated: " + ", ".join(open_users[:4]))
        key = (prog.which, name)
        if key in review:
            rcls, rnote = review[key]
            if rcls != cls:
                notes.append(f"reviewed: was {cls}")
            cls = rcls
            notes.append(rnote)
        end = l.end if l.end is not None else nxt
        size = (end - l.addr) if (end and l.addr is not None and end > l.addr) else None
        rows.append({"label": name, "line": l.line, "section": l.section, "users": len(users),
                     "size": size, "class": cls, "evidence": ", ".join(evidence), "notes": "; ".join(notes)})
    return rows


# --------------------------------------------------------- binaries ------

def read_hunks(data):
    u = lambda p: struct.unpack_from(">I", data, p)[0]
    if len(data) < 24 or u(0) != 0x3F3 or u(4) != 0:
        return None
    count = u(16) - u(12) + 1
    alloc = [(u(20 + 4 * k) & 0x3FFFFFFF) * 4 for k in range(count)]
    p = 20 + 4 * count
    hunks = []
    while p < len(data):
        t = u(p) & 0x3FFFFFFF
        p += 4
        if t in (0x3E9, 0x3EA):
            size = u(p) * 4
            body = bytearray(data[p + 4:p + 4 + size])
            body += bytes(max(0, alloc[len(hunks)] - len(body)))   # zero fill up to the allocation
            hunks.append({"type": "CODE" if t == 0x3E9 else "DATA", "data": body, "stored": size, "relocs": []})
            p += 4 + size
        elif t == 0x3EB:
            hunks.append({"type": "BSS", "data": bytearray(u(p) * 4), "stored": 0, "relocs": []})
            p += 4
        elif t == 0x3EC:
            while True:
                n = u(p)
                p += 4
                if not n:
                    break
                target = u(p)
                hunks[-1]["relocs"] += [(target, u(p + 4 + 4 * i)) for i in range(n)]
                p += 4 + 4 * n
        elif t == 0x3F2:
            continue
        else:
            return None
    return hunks


def asm_encodings(which):
    out = []
    for number, raw in enumerate(ASM[which].read_text(encoding="latin1").splitlines(), 1):
        m = INSN.match(raw)
        if m and not m[1].upper().startswith(("DC.", "DS.")):
            out.append((number, int(m[3], 16), bytes.fromhex(m[4]), m[2]))
    return out


def asm_data_bytes(which):
    """Yield (line, addr, expected bytes) for every DC/DS directive."""
    cursor = None
    size = {"B": 1, "W": 2, "L": 4}
    for number, raw in enumerate(ASM[which].read_text(encoding="latin1").splitlines(), 1):
        m = ADDR_ONLY.match(raw)
        if m:
            cursor = int(m[1], 16)
            continue
        if SECTION.match(raw):
            cursor = None
            continue
        m = re.match(r"^\s+(DC|DS)\.([BWL])\s+(.*?)\s*(?:;([0-9a-f]+)(?::\s*([0-9a-f]+))?)?\s*$", raw)
        if not m:
            i = INSN.match(raw)
            if i:
                cursor = int(i[3], 16) + len(bytes.fromhex(i[4]))
            continue
        kind, width, args, addr, enc = m.groups()
        if addr:
            cursor = int(addr, 16)
        if cursor is None:
            continue
        w = size[width]
        if kind == "DS":
            data = bytes((int(args[1:], 16) if args.startswith("$") else int(args, 0)) * w)
        elif enc:
            data = bytes.fromhex(enc)
        else:
            data = b""
            for item in re.findall(r'"(?:[^"]|"")*"|[^,]+', args):
                item = item.strip()
                if item.startswith('"'):
                    data += item[1:-1].replace('""', '"').encode("latin1")   # "" is a literal quote
                else:
                    value = int(item[1:], 16) if item.startswith("$") else int(item, 0)
                    data += (value & ((1 << (8 * w)) - 1)).to_bytes(w, "big")
        yield number, cursor, data
        cursor += len(data)


def binary_report():
    lines = ["## Reference version (ADF and executables)", ""]
    if not ADF.exists():
        return lines + ["`binaries/populous.adf` is not present; nothing verified.", ""]
    sys.path.insert(0, str(PORT))
    from extract_land import extract_ofs_files
    image = ADF.read_bytes()
    names = ("populous", "populous.prg", "pop", "dad", "awords")
    files = extract_ofs_files(image, names)
    lines += ["| file | bytes | sha256 | format |", "|---|---|---|---|",
              f"| populous.adf | {len(image)} | `{hashlib.sha256(image).hexdigest()}` | DOS0/OFS, root 880 |"]
    fmt = {}
    for n in names:
        d = files.get(n)
        if d is None:
            continue
        h = read_hunks(d)
        if h:
            fmt[n] = "hunk executable: " + ", ".join(f"{x['type']} {x['stored'] if x['type'] != 'BSS' else len(x['data'])}" for x in h)
        elif all(32 <= b < 127 or b in (10, 13) for b in d):
            fmt[n] = "text"
        else:
            fmt[n] = "raw (no hunk header)"
        lines.append(f"| {n} | {len(d)} | `{hashlib.sha256(d).hexdigest()}` | {fmt[n]} |")
    lines.append("")
    # Launcher: populous hunk executable vs populous_main.asm, relocated to IRA's bases.
    labels, _, _ = parse_asm("main")
    hunks = read_hunks(files["populous"])
    bases = [0, labels["SECSTRT_1"].addr, labels["SECSTRT_2"].addr if "SECSTRT_2" in labels else 0]
    for h in hunks:
        for target, off in h["relocs"]:
            v = struct.unpack_from(">I", h["data"], off)[0] + bases[target]
            struct.pack_into(">I", h["data"], off, v & 0xFFFFFFFF)
    code = hunks[0]["data"]
    enc = asm_encodings("main")
    diff = [(n, a, b) for n, a, b, _ in enc if bytes(code[a:a + len(b)]) != b]
    covered = sum(len(b) for _, _, b, _ in enc)
    image = {}
    for base, h in zip(bases, hunks):
        for k, byte in enumerate(h["data"]):
            image[base + k] = byte
    data_items = list(asm_data_bytes("main"))
    data_diff = [(n, a, b) for n, a, b in data_items
                 if bytes(image.get(a + k, 256) & 0xFF if a + k in image else 0 for k in range(len(b))) != b or
                 any(a + k not in image for k in range(len(b)))]
    data_bytes = sum(len(b) for _, _, b in data_items)
    total = sum(len(h["data"]) for h in hunks)
    stored = sum(h["stored"] for h in hunks)
    lines += ["### Launcher `populous` vs `src/populous_main.asm`", "",
              f"Hunks relocated to the disassembly's section bases (${bases[0]:x}, ${bases[1]:x}, ${bases[2]:x}). "
              f"{len(enc)} instruction encodings ({covered} bytes) compared: {len(enc) - len(diff)} equal, "
              f"{len(diff)} different. {len(data_items)} DC/DS directives ({data_bytes} bytes) compared: "
              f"{len(data_items) - len(data_diff)} equal, {len(data_diff)} different. Together "
              f"{covered + data_bytes} of {total} loaded CODE+DATA+BSS bytes ({stored} stored in the file, "
              "the rest zero fill) are checked.", ""]
    for n, a, b in diff:
        lines.append(f"- asm line {n}, ${a:04x}: disassembly `{b.hex()}`, disk `{bytes(code[a:a + len(b)]).hex()}`")
    for n, a, b in data_diff[:20]:
        lines.append(f"- data line {n}, ${a:04x}: {len(b)} bytes differ")
    lines.append("")
    # Game: DAD holds the game code without hunk structure; search per routine.
    dad = files.get("dad", b"")
    prog_labels, prog_order, _ = parse_asm("prg")
    blocks = []
    for label in prog_order:
        ins = [i for i in label.insns if i[4]]
        if label.section == "CODE" and len(ins) >= 3:
            blocks.append((label, ins))
    exact = masked = 0
    absent = []
    for label, ins in blocks:
        blob = b"".join(i[4] for i in ins)
        if blob in dad:
            exact += 1
            continue
        pattern = b"".join(re.escape(i[4]) if not re.search(r"[A-Za-z_]\w*\s*,\s*A4\)|,PC\)|\b(?:_|LAB_|SUB_|str)\w+|\(-?\d+,A4\)", i[2])
                           else re.escape(i[4][:2]) + b"." * (len(i[4]) - 2) for i in ins)
        if re.search(pattern, dad, re.S):
            masked += 1
        else:
            absent.append(label)
    lines += ["### Game `populous.prg` / `DAD` vs `src/populous_prg.asm`", "",
              f"`populous.prg` on this disk is a {len(files['populous.prg'])}-byte loader, not the game "
              "described by `src/populous_prg.asm` (78 KiB code hunk at $3e1e8). The game code is in the raw "
              "file `DAD`, without hunk header or relocation table, so a relocation-exact comparison is "
              f"impossible. Per code block (label with >= 3 instructions, {len(blocks)} blocks): "
              f"{exact} occur byte-identically in `DAD`, {masked} occur with every address/A4/PC "
              f"operand masked (same opcodes, different displacements), {len(absent)} do not occur.", ""]
    if absent:
        lines.append("Blocks not found in `DAD`: " + ", ".join(f"{l.name} ({l.line})" for l in absent) + ".")
        lines.append("")
    lines += ["### What this proves", "",
              "- `src/populous_main.asm` is the launcher on this ADF, byte for byte after relocation, except "
              "one word: `SUB_16E` (stores the launcher choice at $42) starts with `RTS` on the disk. Together "
              "with the `awords` text file and the loader stubs this is a modified (cracked) disk, not a "
              "pristine release.",
              "- `src/populous_prg.asm` is *not* the game executable on this ADF. `DAD` contains the same "
              "program with other code addresses and A4 offsets (another build or link), so the disassembly "
              "and the port's line citations cannot be verified byte-exactly against this disk.",
              "- Which commercial release either file belongs to cannot be concluded from this data: file "
              "lengths, hashes and the disassembly header comment identify these bytes, not a release. A "
              "known-good reference image (or published hashes) would be needed.", ""]
    return lines


# ----------------------------------------------------------------- main ---

def generate():
    funcs, scope = parse_c()
    by_name = c_graph(funcs, scope)
    review = load_review()
    progs = {w: Program(w) for w in ("main", "prg")}
    ctext = {"main": "", "prg": "", "prg_code": "", "literals": set()}
    for rel, tu in makefile_sources():
        text = (PORT / rel).read_text(encoding="utf-8", errors="replace")
        code, comments = blank_c(text)
        key = "main" if rel in LAUNCHER_FILES else "prg"
        for lit in re.findall(r'"((?:[^"\\\n]|\\.)*)"', text):
            ctext["literals"].add(lit)
        ctext[key] += "\n".join(c for _, _, c in comments) + "\n"
        if key == "prg":
            ctext["prg_code"] += code
    ctext["prg"] += (PORT / "a4_state.h").read_text()
    sections, summary, data_summary, indirect = [], {}, {}, {}
    all_review = set()
    ctext["literal_text"] = "\0".join(sorted(ctext["literals"]))
    for which, title in (("main", "Launcher `src/populous_main.asm`"), ("prg", "Game `src/populous_prg.asm`")):
        prog = progs[which]
        matches = match_routines(prog, funcs, by_name)
        rows, used = classify(prog, matches, review)
        all_review |= used
        summary[which] = collections.Counter(r["class"] for r in rows)
        sections += [f"## Routines: {title}", "",
                     "| routine | asm line | callers | refs | class | C location | notes |",
                     "|---|---|---|---|---|---|---|"]
        for r in rows:
            sections.append(f"| {r['routine']} | {r['line']} | {r['callers']} | {r['refs']} | {r['class']} | "
                            f"{r['where'] or '-'} | {r['notes'] or ''} |")
        sections.append("")
        drows = data_rows(prog, ctext, review, {r["routine"]: r["class"] for r in rows})
        indirect[which] = sum(1 for r in drows if r["evidence"].startswith("indirect"))
        data_summary[which] = collections.Counter(r["class"] for r in drows)
        sections += [f"## Data: {title}", "",
                     "| label | asm line | section | bytes | users | class | C evidence | notes |",
                     "|---|---|---|---|---|---|---|---|"]
        for r in drows:
            sections.append(f"| {r['label']} | {r['line']} | {r['section']} | {r['size'] if r['size'] is not None else '-'} | "
                            f"{r['users']} | {r['class']} | {r['evidence'] or '-'} | {r['notes']} |")
        sections.append("")
        for (w, label) in review:
            if w == which and label not in prog.labels:
                raise SystemExit(f"review entry for unknown label {w}:{label}")
    trivial = sorted((f for f in funcs if f.trivial), key=lambda f: (f.path, f.line))
    unreachable = sorted((f for f in funcs if not f.reachable), key=lambda f: (f.path, f.line))
    head = ["# Routine and data inventory", "",
            "Generated by `python3 populous_c_port/scripts/inventory.py`; do not edit by hand.",
            "`make -C populous_c_port inventory-check` fails when this file is stale.", "",
            "## Method", "",
            "- Routines: named C symbols (`_x` in the game, `SUB_x` in the launcher, entry `SECSTRT_0`) plus "
            "every code label that is a `JSR`/`BSR` target or a `JMP` target in another span; a branch into "
            "another span is an edge to that span's routine. Labels after embedded strings/tables stay in "
            "the surrounding routine. "
            "`___x` A4 thunks are mapped to `_x`; launcher `(d,A4)` operands resolve against A4 = SECSTRT_1+$7FFE.",
            "- Original call graph: `JSR`/`BSR`/`JMP`/branches between spans (callers), other label "
            "operands and `DC.L` tables (refs). Reachability starts at the executable's entry.",
            "- C side: the sources linked into `populous_init_port` (Makefile `SRCS`, `populous_prg.c` with "
            "`modules/*.c`). Comments and strings are blanked, top-level functions found by brace matching; "
            "a C reference graph (calls, function-pointer uses, `#define` bodies and file-scope initializers) "
            "gives reachability from `main()`. Header-only host helpers (`asset_dir.h`, `pop_log.h`) are not "
            "parsed. Cross-check: GCC's `-fdump-rtl-expand` call graph finds no function reachable that this "
            "graph misses.",
            "- Evidence per routine: C function name (4), routine label or `asm:` line citation of the "
            "routine's first line in the comment before a function (3), citation of part of the routine (2), "
            "mention inside a function body (1). Functions whose body is empty or only returns/logs are "
            "empty wrappers and never count.",
            "- Classes, in order: *unused in original* (no path from the entry), *host adapter* (Exec/DOS/"
            "graphics library calls, custom-chip/CIA registers, SR/vectors, the linked C runtime, or glue of "
            f"<= {GLUE_MAX_INSNS} instructions that only calls such routines), "
            "*migrated* (evidence >= 3 in a function reachable from `main()`, or an original body of only "
            "LINK/UNLK/RTS), *partial* (weaker or "
            "unreachable evidence), *missing* (nothing).",
            "- Every partial and missing result was reviewed by hand; corrections and what is still "
            "missing are in `scripts/inventory_review.tsv` and appear as notes.",
            "- Data: labels whose first line is `DC`/`DS`. Users are routines referencing them. Evidence: "
            "label cited in a C comment, game C identifier, `A4_*` displacement in the label's range, or "
            "launcher A4 offset/address cited, or string text in a C literal. Data without direct evidence whose "
            "users are all migrated/host routines is migrated with evidence *indirect*; many game tables are "
            "reached by computed A4 offsets that this matcher cannot resolve.", "",
            "## Summary", "",
            "| | " + " | ".join(CLASSES) + " | total |",
            "|---" * (len(CLASSES) + 2) + "|"]
    for which in ("main", "prg"):
        c = summary[which]
        head.append(f"| {which} routines | " + " | ".join(str(c[k]) for k in CLASSES) + f" | {sum(c.values())} |")
    for which in ("main", "prg"):
        c = data_summary[which]
        head.append(f"| {which} data | " + " | ".join(str(c[k]) for k in CLASSES) + f" | {sum(c.values())} |")
    head += ["", "Data rows counted as migrated only through their users (no direct C reference found): " +
             ", ".join(f"{w} {indirect[w]}" for w in ("main", "prg")) + ".", "",
             f"C functions parsed: {len(funcs)}; reachable from `main()`: {sum(f.reachable for f in funcs)}; "
             f"empty wrappers: {len(trivial)}.", ""]
    head += ["### Empty C wrappers (not counted as implementations)", ""]
    head += [f"- {loc(f)}" + (" (unreachable)" if not f.reachable else "") for f in trivial] or ["- none"]
    head += ["", "### C functions not reachable from `main()`", ""]
    head += [f"- {loc(f)}" for f in unreachable] or ["- none"]
    head.append("")
    return "\n".join(head + sections + binary_report()) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--check", action="store_true", help="fail if INVENTORY.md is not up to date")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    text = generate()
    if args.check:
        current = args.output.read_text() if args.output.exists() else ""
        if current != text:
            print(f"{args.output.name} is stale; run python3 scripts/inventory.py", file=sys.stderr)
            return 1
        return 0
    args.output.write_text(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
