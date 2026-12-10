#!/usr/bin/env python3
"""blockmap.py -- turn a source tree into an interactive block-diagram viewer.

    python3 blockmap.py ROOT [ROOT ...] [-o blockmap.html] [--json blockmap.json]

Each ROOT becomes one project in the viewer. Understood sources:

  * Verilog / SystemVerilog (.v .sv .vh .svh)
      module  -> block with input pins left, output pins right, inout pins below
      body    -> child instances (drill-down) + one "process" block per
                 always/assign, showing which nets it reads and drives
  * Python (.py)          class -> block; constructor args and command methods in,
                          Qt Signals and value-returning methods out; composed
                          objects become children, signal.connect() becomes wires
  * C++ headers (.h .hpp) class/struct -> block; void methods in, others out

Nothing outside the standard library is needed. The output is a single HTML
file you can open offline (fonts fall back if Google Fonts is unreachable).

Extending: every parser returns plain dicts (see Unit below). Add a parser for
a new language by producing the same dict shape and registering the file
suffix in PARSERS at the bottom of the parser section.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from pathlib import Path

SKIP_DIRS = {".git", "out", "build", "dist", "__pycache__", "node_modules", ".venv", "venv",
             "docs", ".vscode", ".idea", "_skbuild"}
HDL_SUFFIX = {".v", ".sv", ".vh", ".svh"}
PY_SUFFIX = {".py"}
CPP_SUFFIX = {".h", ".hpp", ".hh", ".hxx"}

# ----------------------------------------------------------------------------
# Unit shape shared by every parser
#   {
#     id, name, kind: module|testbench|constants|class|struct|pymodule|project
#     lang: hdl|py|cpp, file, line, end,
#     doc, purpose,
#     params: [{name, value, local}],
#     ports:  [{name, dir: in|out|inout, width, type, note}],
#     children: [{id, name, type, ref, kind: inst|proc|hub, label, sub,
#                 pins:[{name, dir, width}], line, end, gen, tags:[]}],
#     edges: [{a:[node,pin], b:[node,pin], net, bus}],   node "@" = parent frame
#     facts: [str]        -- "what it does" bullet points
#     signals: [{name, width, mem}]
#   }
# ----------------------------------------------------------------------------

SV_KEYWORDS = set("""
accept_on alias always always_comb always_ff always_latch and assert assign assume automatic before
begin bind bins binsof bit break buf bufif0 bufif1 byte case casex casez cell chandle checker class
clocking cmos config const constraint context continue cover covergroup coverpoint cross deassign
default defparam design disable dist do edge else end endcase endchecker endclass endclocking
endconfig endfunction endgenerate endgroup endinterface endmodule endpackage endprimitive endprogram
endproperty endspecify endsequence endtable endtask enum event eventually expect export extends
extern final first_match for force foreach forever fork forkjoin function generate genvar global
highz0 highz1 if iff ifnone ignore_bins illegal_bins implements implies import incdir include initial
inout input inside instance int integer interconnect interface intersect join join_any join_none
large let liblist library local localparam logic longint macromodule matches medium modport module
nand negedge nettype new nexttime nmos nor noshowcancelled not notif0 notif1 null or output package
packed parameter pmos posedge primitive priority program property protected pull0 pull1 pulldown
pullup pulsestyle_ondetect pulsestyle_onevent pure rand randc randcase randsequence rcmos real
realtime ref reg reject_on release repeat restrict return rnmos rpmos rtran rtranif0 rtranif1 s_always
s_eventually s_nexttime s_until s_until_with scalared sequence shortint shortreal showcancelled signed
small soft solve specify specparam static string strong strong0 strong1 struct super supply0 supply1
sync_accept_on sync_reject_on table tagged task this throughout time timeprecision timeunit tran
tranif0 tranif1 tri tri0 tri1 triand trior trireg type typedef union unique unique0 unsigned until
until_with untyped use uwire var vectored virtual void wait wait_order wand weak weak0 weak1 while
wildcard wire with within wor xnor xor
""".split())
PRIMITIVES = {"and", "or", "nand", "nor", "xor", "xnor", "not", "buf", "bufif0", "bufif1",
              "notif0", "notif1"}
NET_TYPES = r"(?:wire|logic|reg|tri|tri0|tri1|wand|wor|uwire|bit|byte|int|integer|shortint|longint|var|signed|unsigned)"
CLOCKISH = re.compile(r"^(clk|clock|i_clk|clk_i|sys_clk)$", re.I)
RESETISH = re.compile(r"^(n?rst|n?reset|rst_?n|reset_?n|areset|arst|i_rst)$", re.I)


def blank(text: str) -> str:
    """Replace comments and string literals with spaces, keeping offsets and newlines."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        elif c == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"' and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            for k in range(i + 1, min(j, n)):
                out[k] = " "
            i = j + 1
        else:
            i += 1
    return "".join(out)


def match_paren(s: str, i: int, open_="(", close=")") -> int:
    """s[i] == open_; return index of the matching close (or len(s)-1)."""
    depth = 0
    for j in range(i, len(s)):
        if s[j] == open_:
            depth += 1
        elif s[j] == close:
            depth -= 1
            if depth == 0:
                return j
    return len(s) - 1


def split_top(s: str, sep: str = ",") -> list[str]:
    parts, depth, cur = [], 0, []
    for ch in s:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur))
    return parts


def line_of(text: str, off: int) -> int:
    return text.count("\n", 0, off) + 1


def squash(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def clean_doc(raw: str) -> str:
    """Strip comment markers from a /* */ or // block, keep line structure."""
    raw = raw.strip()
    if raw.startswith("/*"):
        raw = raw[2:]
        if raw.endswith("*/"):
            raw = raw[:-2]
        lines = [re.sub(r"^\s*\*? ?", "", l) for l in raw.split("\n")]
    else:
        lines = [re.sub(r"^\s*// ?", "", l) for l in raw.split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(l.rstrip() for l in lines)


def purpose_of(doc: str, name: str) -> str:
    """Pull the 'Purpose:' section, else the first prose paragraph."""
    if not doc:
        return ""
    lines = doc.split("\n")
    for i, l in enumerate(lines):
        if re.match(r"^\s*Purpose\s*:", l, re.I):
            rest = l.split(":", 1)[1].strip()
            body = [rest] if rest else []
            for m in lines[i + 1:]:
                if re.match(r"^\s*[A-Z][\w /&-]{1,30}:\s*$", m) or (not m.strip() and body):
                    break
                if m.strip():
                    body.append(m.strip().lstrip("- "))
            return " ".join(body)
    para = []
    for l in lines:
        t = l.strip()
        if not t:
            if para:
                break
            continue
        if t.lower().rstrip(".") in (name.lower(), name.lower() + " gate") or re.match(r"^[\w.]+\.(s?vh?|py|hpp|cpp)$", t):
            continue
        if re.match(r"^[A-Z][\w /&-]{1,30}:\s*$", t):
            if para:
                break
            continue
        para.append(t.lstrip("- "))
    return " ".join(para)[:400]


def doc_before(text: str, off: int) -> str:
    """Nearest comment block above `off`, allowing directives and blank lines between."""
    head = text[:off]
    lines = head.split("\n")
    # walk upward over blank / directive / single-line comment lines
    i = len(lines) - 2 if lines and not lines[-1].strip() else len(lines) - 1
    if i >= 0 and lines[i].strip() == "" and i == len(lines) - 1:
        i -= 1
    buf_end = None
    while i >= 0:
        t = lines[i].strip()
        if t == "" or t.startswith("`") or t.startswith("//`") or t.startswith("// `") or t.startswith("#"):
            if buf_end is not None and t == "":
                break
            i -= 1
            continue
        if t.endswith("*/"):
            j = i
            while j >= 0 and "/*" not in lines[j]:
                j -= 1
            return clean_doc("\n".join(lines[max(j, 0):i + 1])[lines[max(j, 0)].find("/*"):])
        if t.startswith("//"):
            j = i
            while j - 1 >= 0 and lines[j - 1].strip().startswith("//"):
                j -= 1
            return clean_doc("\n".join(lines[j:i + 1]))
        break
    return ""


def slug(*parts: str) -> str:
    s = "-".join(p for p in parts if p)
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")
    return s or "x"


# ----------------------------------------------------------------------------
# HDL
# ----------------------------------------------------------------------------
PORT_RE = re.compile(
    r"^\s*(?P<dir>input|output|inout|ref)?\s*"
    r"(?P<type>(?:(?:" + NET_TYPES + r")\s+)*(?:" + NET_TYPES + r")?)\s*"
    r"(?P<iface>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?\s+(?=[A-Za-z_]))?"
    r"(?P<packed>(?:\[[^\]]*\]\s*)*)"
    r"(?P<name>[A-Za-z_]\w*)\s*(?P<unpacked>(?:\[[^\]]*\]\s*)*)(?:=.*)?$", re.S)


def width_text(packed: str) -> str:
    return squash(packed).replace(" ", "")


def parse_port_list(src: str):
    ports, cur_dir, cur_type, cur_packed = [], None, "", ""
    items = split_top(src)
    ansi = any(re.search(r"\b(input|output|inout|ref)\b", it) for it in items)
    for it in items:
        it = squash(it)
        if not it:
            continue
        if not ansi:
            m = re.match(r"^\.?([A-Za-z_]\w*)", it)
            if m:
                ports.append({"name": m.group(1), "dir": "", "width": "", "type": ""})
            continue
        m = PORT_RE.match(it)
        if not m:
            continue
        if m.group("dir"):
            cur_dir = {"input": "in", "output": "out", "inout": "inout", "ref": "inout"}[m.group("dir")]
            cur_type = squash(m.group("type") or "")
            cur_packed = width_text(m.group("packed") or "")
        elif m.group("type") or m.group("packed"):
            cur_type = squash(m.group("type") or "")
            cur_packed = width_text(m.group("packed") or "")
        iface = (m.group("iface") or "").strip()
        ports.append({"name": m.group("name"), "dir": cur_dir or ("inout" if iface else "in"),
                      "width": cur_packed, "type": iface or cur_type})
    return ports


def parse_params(src: str, local=False):
    out = []
    for it in split_top(src):
        it = squash(it)
        it = re.sub(r"^(parameter|localparam)\s+", "", it)
        m = re.match(r"^(?:[\w:]+\s+)?(?:\[[^\]]*\]\s*)?([A-Za-z_]\w*)\s*(?:=\s*(.*))?$", it)
        if m:
            out.append({"name": m.group(1), "value": (m.group(2) or "").strip(), "local": local})
    return out


IDENT = re.compile(r"(?<![\w$.'`])([A-Za-z_]\w*)(?![\w'])")


def idents(expr: str) -> list[str]:
    """Identifiers in an expression, skipping hierarchical refs, sized literals and keywords."""
    out = []
    for m in IDENT.finditer(expr):
        name = m.group(1)
        nxt = expr[m.end():m.end() + 1]
        if nxt == "." or name in SV_KEYWORDS or name.startswith("$"):
            continue
        # skip base specifiers like 'h00 (already excluded by lookbehind) and numbers like 4'hF
        out.append(name)
    return out


def find_blocks(body: str, start_kw: str, end_kw: str):
    """Spans of start_kw ... end_kw (nesting aware)."""
    spans = []
    tok = re.compile(r"\b(%s|%s)\b" % (start_kw, end_kw))
    stack = []
    for m in tok.finditer(body):
        if m.group(1) == start_kw:
            stack.append(m.start())
        elif stack:
            s = stack.pop()
            if not stack:
                spans.append((s, m.end()))
    return spans


def statement_end(body: str, i: int) -> int:
    """From index i (start of a statement after always/initial header), find its end."""
    m = re.compile(r"\s*").match(body, i)
    j = m.end()
    if body.startswith("begin", j):
        depth = 0
        for t in re.finditer(r"\b(begin|end|case|casex|casez|endcase|fork|join|join_any|join_none)\b", body[j:]):
            w = t.group(1)
            if w in ("begin", "case", "casex", "casez", "fork"):
                depth += 1
            else:
                depth -= 1
                if depth == 0:
                    return j + t.end()
        return len(body)
    if re.match(r"(case[xz]?|unique\s+case|priority\s+case)\b", body[j:]):
        e = re.compile(r"\bendcase\b").search(body, j)
        return e.end() if e else len(body)
    if body.startswith("if", j) or body.startswith("for", j) or body.startswith("@", j):
        # if (...) stmt [else stmt]  -- recurse through the head
        k = body.find("(", j)
        if k >= 0 and body.startswith("@", j) is False:
            k2 = match_paren(body, k)
            e = statement_end(body, k2 + 1)
            m2 = re.compile(r"\s*else\b").match(body, e)
            if m2 and body.startswith("if", j):
                return statement_end(body, m2.end())
            return e
    e = body.find(";", j)
    return len(body) if e < 0 else e + 1


LHS_RE = re.compile(r"([A-Za-z_]\w*)\s*(?:\[[^\]]*\]\s*)*(?:\.\w+\s*)?(<=|=)(?!=)")
CONCAT_LHS_RE = re.compile(r"\{([^{}]*)\}\s*(<=|=)(?!=)")


def lhs_targets(code: str) -> list[str]:
    out = []
    for m in LHS_RE.finditer(code):
        k = m.start() - 1
        while k >= 0 and code[k] in " \t\n":
            k -= 1
        prev = code[k] if k >= 0 else ";"
        word = re.search(r"(\w+)$", code[:k + 1])
        if prev in ";):" or (word and word.group(1) in ("begin", "else", "end", "default", "assign")) or k < 0:
            if m.group(1) not in SV_KEYWORDS:
                out.append(m.group(1))
    for m in CONCAT_LHS_RE.finditer(code):
        k = m.start() - 1
        while k >= 0 and code[k] in " \t\n":
            k -= 1
        if k < 0 or code[k] in ";):" or code[:k + 1].endswith(("begin", "else", "assign")):
            out += idents(m.group(1))
    seen, res = set(), []
    for n in out:
        if n not in seen:
            seen.add(n)
            res.append(n)
    return res


def describe_sens(head: str):
    head = squash(head)
    edges = re.findall(r"(posedge|negedge)\s+([A-Za-z_]\w*)", head)
    return edges


def parse_hdl_file(path: Path, rel: str, text: str):
    units = []
    clean = blank(text)
    # file-level constants (parameters / defines outside any module)
    mod_spans = []
    for m in re.finditer(r"\b(module|macromodule|interface|program)\s+(?:automatic\s+|static\s+)?([A-Za-z_]\w*)", clean):
        kw = m.group(1)
        endkw = {"module": "endmodule", "macromodule": "endmodule", "interface": "endinterface",
                 "program": "endprogram"}[kw]
        e = re.compile(r"\b%s\b" % endkw).search(clean, m.end())
        end = e.end() if e else len(clean)
        mod_spans.append((m.start(), end, m.group(2), kw))

    outside = clean
    for s, e, _, _ in mod_spans:
        outside = outside[:s] + " " * (e - s) + outside[e:]
    consts = []
    for m in re.finditer(r"\b(parameter|localparam)\b([^;]*);", outside):
        consts += parse_params(m.group(2), m.group(1) == "localparam")
    for m in re.finditer(r"`define\s+([A-Za-z_]\w*)\s*(.*)", outside):
        consts.append({"name": "`" + m.group(1), "value": m.group(2).strip(), "local": False})
    if consts and not mod_spans:
        doc = ""
        mdoc = re.match(r"\s*(/\*.*?\*/)", text, re.S)
        if mdoc:
            doc = clean_doc(mdoc.group(1))
        groups = []
        # group by the comment line directly above each run of parameters
        cur = None
        for i, l in enumerate(text.split("\n")):
            t = l.strip()
            if re.match(r"^//\s*\w", t) and not re.match(r"^//\s*=+", t):
                cur = t.lstrip("/ ").split("//")[0].strip()
            m = re.match(r"^(parameter|localparam)\b", t)
            if m and cur is not None:
                if not groups or groups[-1]["title"] != cur:
                    groups.append({"title": cur, "names": []})
                pm = re.match(r"^(?:parameter|localparam)\s+(?:\w+\s+)?([A-Za-z_]\w*)", t)
                if pm:
                    groups[-1]["names"].append(pm.group(1))
        units.append({
            "id": slug("k", rel), "name": Path(rel).name, "kind": "constants", "lang": "hdl",
            "file": rel, "line": 1, "end": text.count("\n") + 1, "doc": doc,
            "purpose": purpose_of(doc, Path(rel).name) or "Shared constants included by other files.",
            "params": consts, "ports": [], "children": [], "edges": [], "signals": [],
            "facts": [f"{len(consts)} constants" + (f" in {len(groups)} groups: " + ", ".join(g['title'] for g in groups) if groups else "")],
            "groups": groups,
        })

    for s, e, name, kw in mod_spans:
        units.append(parse_module(text, clean, rel, s, e, name, kw))
    return units


def parse_module(text, clean, rel, s, e, name, kw):
    src = clean[s:e]
    hdr_end = src.find(";")
    # header: module NAME [import ...;] [#(params)] [(ports)] ;
    i = re.compile(r"\b%s\b" % re.escape(name)).search(src).end()
    params, ports = [], []
    j = i
    while j < len(src) and src[j].isspace():
        j += 1
    while src.startswith("import", j):
        j = src.find(";", j) + 1
        while j < len(src) and src[j].isspace():
            j += 1
    if j < len(src) and src[j] == "#":
        k = src.find("(", j)
        k2 = match_paren(src, k)
        params = parse_params(src[k + 1:k2])
        j = k2 + 1
        while j < len(src) and src[j].isspace():
            j += 1
    if j < len(src) and src[j] == "(":
        k2 = match_paren(src, j)
        ports = parse_port_list(src[j + 1:k2])
        hdr_end = src.find(";", k2)
    body_off = hdr_end + 1
    body = src[body_off:]
    body = re.sub(r"\bend(module|interface|program)\b\s*$", " " * 9, body.rstrip())

    # non-ANSI declarations
    known = {p["name"]: p for p in ports}
    for m in re.finditer(r"(?<![\w.])(input|output|inout)\b([^;]*);", body):
        dir_ = {"input": "in", "output": "out", "inout": "inout"}[m.group(1)]
        decl = m.group(2)
        mm = re.match(r"\s*((?:" + NET_TYPES + r"\s+)*)((?:\[[^\]]*\]\s*)*)(.*)$", decl, re.S)
        typ, packed, names = squash(mm.group(1)), width_text(mm.group(2)), mm.group(3)
        for nm in split_top(names):
            nmm = re.match(r"\s*([A-Za-z_]\w*)", nm)
            if not nmm:
                continue
            n = nmm.group(1)
            if n in known:
                known[n].update(dir=dir_, width=packed, type=typ)
            else:
                p = {"name": n, "dir": dir_, "width": packed, "type": typ}
                ports.append(p)
                known[n] = p
    for p in ports:
        p["dir"] = p["dir"] or "in"

    # strip function/task bodies before looking for instances & processes
    work = body
    funcs = []
    for kw2, ekw in (("function", "endfunction"), ("task", "endtask")):
        for a, b in find_blocks(work, kw2, ekw):
            fm = re.match(r"%s\s+(?:automatic\s+|static\s+)?(?:[\w:]+\s+)?(?:\[[^\]]*\]\s*)?([A-Za-z_]\w*)" % kw2, work[a:b])
            if fm:
                funcs.append((kw2, fm.group(1), a, b, work[a:b]))
            work = work[:a] + " " * (b - a) + work[b:]

    # body parameters
    for m in re.finditer(r"\b(parameter|localparam)\b([^;]*);", work):
        params += parse_params(m.group(2), m.group(1) == "localparam")
    param_names = {p["name"] for p in params}

    # typedef enums (FSM states)
    enums = []
    for m in re.finditer(r"\btypedef\s+enum\b[^{]*\{([^}]*)\}\s*([A-Za-z_]\w*)\s*;", work):
        lits = [squash(x).split("=")[0].strip() for x in m.group(1).split(",") if x.strip()]
        enums.append({"type": m.group(2), "states": lits})
        param_names |= set(lits)
        param_names.add(m.group(2))
    for m in re.finditer(r"\benum\b[^{;]*\{([^}]*)\}\s*([A-Za-z_][\w, ]*)\s*;", work):
        lits = [squash(x).split("=")[0].strip() for x in m.group(1).split(",") if x.strip()]
        if not any(e["states"] == lits for e in enums):
            enums.append({"type": m.group(2).strip(), "states": lits})
            param_names |= set(lits)

    genvars = set()
    for m in re.finditer(r"\bgenvar\s+([^;]*);", work):
        genvars |= {x.strip() for x in m.group(1).split(",")}
    for m in re.finditer(r"\bfor\s*\(\s*(?:genvar|int|integer)\s+([A-Za-z_]\w*)", work):
        genvars.add(m.group(1))
    for m in re.finditer(r"\bfor\s*\(\s*([A-Za-z_]\w*)\s*=", work):
        genvars.add(m.group(1))

    # signal declarations
    signals = []
    enum_types = {e["type"] for e in enums}
    decl_re = re.compile(r"(?<![\w.])((?:" + NET_TYPES + r")(?:\s+" + NET_TYPES + r")*|" +
                         "|".join(re.escape(t) for t in enum_types if t) + (r"|" if enum_types else "") +
                         r"(?!x)x)\s*((?:\[[^\]]*\]\s*)*)([A-Za-z_][^;()]*);")
    for m in decl_re.finditer(work):
        before = work[max(0, m.start() - 200):m.start()]
        if before.strip() and not re.search(r"(?:[;)]|\bbegin\s*:\s*\w+|\b(?:begin|end|endgenerate|generate|endcase|else))\s*$", before):
            continue
        packed = width_text(m.group(2))
        for item in split_top(m.group(3)):
            im = re.match(r"\s*([A-Za-z_]\w*)\s*((?:\[[^\]]*\]\s*)*)", item)
            if im and im.group(1) not in SV_KEYWORDS and im.group(1) not in known:
                if not any(sg["name"] == im.group(1) for sg in signals):
                    signals.append({"name": im.group(1), "width": packed, "mem": width_text(im.group(2)),
                                    "type": squash(m.group(1))})
    nets = {p["name"] for p in ports} | {sg["name"] for sg in signals}

    gen_spans = find_blocks(work, "generate", "endgenerate")
    loop_spans = []
    for m in re.finditer(r"\bfor\s*\(", work):
        k = work.find("(", m.start())
        k2 = match_paren(work, k)
        loop_spans.append((m.start(), statement_end(work, k2 + 1)))

    def in_spans(off, spans):
        return any(a <= off < b for a, b in spans)

    abs_off = s + body_off

    # instances
    children = []
    inst_re = re.compile(r"(?<![\w$.`'])([A-Za-z_]\w*)\s*(#\s*\(|(?=[A-Za-z_]\w*\s*(?:\[[^\]]*\]\s*)?\())")
    taken = []
    pos = 0
    while True:
        m = inst_re.search(work, pos)
        if not m:
            break
        typ = m.group(1)
        pos = m.end()
        if (typ in SV_KEYWORDS and typ not in PRIMITIVES) or typ in nets or typ in param_names:
            continue
        k = m.end()
        pov = ""
        if m.group(2).startswith("#"):
            p0 = work.find("(", m.start(2))
            p1 = match_paren(work, p0)
            pov = work[p0 + 1:p1]
            k = p1 + 1
        mm = re.compile(r"\s*([A-Za-z_]\w*)?\s*(\[[^\]]*\])?\s*\(").match(work, k)
        if not mm:
            continue
        iname = mm.group(1) or ""
        if iname in SV_KEYWORDS:
            continue
        if not iname and typ not in PRIMITIVES:
            continue
        c0 = mm.end() - 1
        c1 = match_paren(work, c0)
        if not re.compile(r"\s*[;,]").match(work, c1 + 1):
            continue
        # avoid matching statements inside always blocks like "foo bar(x);" is still an instance
        conns_raw = work[c0 + 1:c1]
        conns = []
        for idx, it in enumerate(split_top(conns_raw)):
            t = it.strip()
            nm = re.match(r"^\.\s*([A-Za-z_]\w*)\s*(?:\((.*)\))?$", t, re.S)
            if t == ".*":
                conns.append({"port": "*", "expr": "*"})
            elif nm:
                expr = nm.group(2) if nm.group(2) is not None else nm.group(1)
                conns.append({"port": nm.group(1), "expr": squash(expr)})
            else:
                conns.append({"port": idx, "expr": squash(t)})
        povs = []
        for it in split_top(pov):
            pm = re.match(r"^\s*\.\s*([A-Za-z_]\w*)\s*\((.*)\)\s*$", it, re.S)
            povs.append(f"{pm.group(1)}={squash(pm.group(2))}" if pm else squash(it))
        line = line_of(text, abs_off + m.start())
        children.append({
            "kind": "inst", "type": typ, "name": iname or f"{typ}_{len(children)}",
            "conns": conns, "params": povs, "line": line,
            "end": line_of(text, abs_off + c1),
            "gen": "for" if in_spans(m.start(), loop_spans) else ("generate" if in_spans(m.start(), gen_spans) else ""),
            "array": (mm.group(2) or "").replace(" ", ""),
            "prim": typ in PRIMITIVES,
        })
        taken.append((m.start(), c1 + 1))
        pos = c1 + 1

    # processes: always*, initial, final, assign
    procs = []
    for m in re.finditer(r"\b(always_ff|always_comb|always_latch|always|initial|final)\b", work):
        if in_spans(m.start(), taken):
            continue
        kind = m.group(1)
        k = m.end()
        head = ""
        mm = re.compile(r"\s*@\s*").match(work, k)
        if mm:
            k = mm.end()
            if k < len(work) and work[k] == "(":
                k2 = match_paren(work, k)
                head = work[k:k2 + 1]
                k = k2 + 1
            elif work.startswith("*", k):
                head = "(*)"
                k += 1
        endp = statement_end(work, k)
        code = work[m.start():endp]
        procs.append((kind, head, m.start(), endp, code))
    for m in re.finditer(r"(?<![\w.])assign\b", work):
        if in_spans(m.start(), taken):
            continue
        endp = work.find(";", m.end())
        endp = len(work) if endp < 0 else endp + 1
        # skip if inside an always (procedural assign)
        if any(a <= m.start() < b for _, _, a, b, _ in procs):
            continue
        procs.append(("assign", "", m.start(), endp, work[m.start():endp]))
    for kw2, fname, a, b, code in funcs:
        if kw2 == "task":
            procs.append(("task " + fname, "", a, b, code))
    procs.sort(key=lambda p: p[2])

    proc_nodes = []
    nassign = sum(1 for p in procs if p[0] == "assign")
    group_assign = nassign > 8
    gsrc = {"reads": [], "writes": [], "lines": [], "codes": []}
    guards = []
    for kind, head, a, b, code in list(procs):
        if kind == "initial" and re.search(r"\$(fatal|error)", code) and not lhs_targets(code):
            guards.append(squash(code))
            procs.remove((kind, head, a, b, code))
    for kind, head, a, b, code in procs:
        writes = [w for w in lhs_targets(code) if w in nets]
        sens = describe_sens(head)
        reads = []
        for n in idents(code):
            if n in nets and n not in reads:
                reads.append(n)
        # a net written and only appearing on LHS is not a read
        lhs_only = []
        for w in writes:
            occ = len(re.findall(r"(?<![\w.])%s(?!\w)" % re.escape(w), code))
            lhs_hits = len(re.findall(r"(?<![\w.])%s\s*(?:\[[^\]]*\]\s*)*(?:<=|=)(?!=)" % re.escape(w), code))
            if occ <= lhs_hits:
                lhs_only.append(w)
        reads = [r for r in reads if r not in lhs_only]
        for _, clk in sens:
            if clk in reads:
                reads.remove(clk)
            reads.insert(0, clk)
        line = line_of(text, abs_off + a)
        tags = []
        if re.search(r"\bcase[xz]?\s*\(", code):
            tags += ["case(" + squash(x) + ")" for x in re.findall(r"\bcase[xz]?\s*\(([^)]*)\)", code)]
        nif = len(re.findall(r"\bif\s*\(", code))
        if nif:
            tags.append(f"{nif} if")
        if re.search(r"\$(display|monitor|write|strobe)", code):
            tags.append("prints")
        if re.search(r"\$(finish|stop)", code):
            tags.append("ends sim")
        if re.search(r"#\s*\d", code):
            tags.append("delays")
        if kind == "assign" and group_assign:
            gsrc["reads"] += [r for r in reads if r not in gsrc["reads"]]
            gsrc["writes"] += [w for w in writes if w not in gsrc["writes"]]
            gsrc["lines"].append(line)
            gsrc["codes"].append(squash(code))
            continue
        if kind in ("always_ff",) or (kind == "always" and sens):
            label = f"{'always_ff' if kind == 'always_ff' else 'always'} @(" + " or ".join(f"{e} {c}" for e, c in sens) + ")"
            role = "seq"
        elif kind in ("always_comb", "always_latch") or (kind == "always" and head in ("(*)", "")):
            label = kind if kind != "always" else "always @(*)"
            role = "comb" if kind != "always_latch" else "latch"
        elif kind == "always":
            label = "always @" + squash(head)
            role = "comb"
        elif kind == "assign":
            label = "assign " + ", ".join(writes[:2]) if writes else "assign"
            role = "comb"
        elif kind.startswith("task"):
            label = kind
            role = "task"
        else:
            label = kind
            role = "init"
        proc_nodes.append({
            "kind": "proc", "role": role, "name": label, "label": label, "reads": reads, "writes": writes,
            "line": line, "end": line_of(text, abs_off + b - 1), "tags": tags[:4],
            "code": squash(code)[:160] if kind == "assign" else "",
            "gen": "for" if in_spans(a, loop_spans) else ("generate" if in_spans(a, gen_spans) else ""),
        })
    if group_assign:
        proc_nodes.insert(0, {
            "kind": "proc", "role": "comb", "name": f"assign ×{nassign}", "label": f"assign ×{nassign}",
            "reads": gsrc["reads"], "writes": gsrc["writes"], "line": min(gsrc["lines"]),
            "end": max(gsrc["lines"]), "tags": ["continuous"], "code": " ".join(gsrc["codes"])[:240], "gen": "",
            "lines": gsrc["lines"],
        })

    # cap process count for readability
    if len(proc_nodes) > 18:
        merged = {}
        for p in proc_nodes:
            key = p["role"]
            g = merged.setdefault(key, {"kind": "proc", "role": key, "reads": [], "writes": [], "line": p["line"],
                                        "end": p["end"], "tags": [], "code": "", "gen": "", "n": 0})
            g["n"] += 1
            g["reads"] += [r for r in p["reads"] if r not in g["reads"]]
            g["writes"] += [w for w in p["writes"] if w not in g["writes"]]
            g["end"] = max(g["end"], p["end"])
        proc_nodes = []
        for key, g in merged.items():
            g["name"] = g["label"] = {"seq": "clocked", "comb": "combinational", "latch": "latch", "init": "initial", "task": "task"}[key] + f" ×{g['n']}"
            proc_nodes.append(g)

    doc = doc_before(text, s)
    has_tb = bool(re.search(r"\$(finish|stop|dumpfile)", work)) or (not ports and bool(children or procs))
    ukind = "testbench" if (not ports and has_tb) else ("interface" if kw == "interface" else "module")

    facts = []
    nseq = sum(1 for p in proc_nodes if p["role"] == "seq")
    clocks = sorted({c for kind, head, *_ in procs for _, c in describe_sens(head)})
    if nseq:
        facts.append(f"Sequential: {nseq} clocked process{'es' if nseq > 1 else ''}" +
                     (f" on {', '.join(clocks)}" if clocks else ""))
    ncomb = sum(1 for p in procs if p[0] in ("always_comb",) or (p[0] == "always" and not describe_sens(p[1])))
    if ncomb or nassign:
        bits = []
        if nassign:
            bits.append(f"{nassign} continuous assign{'s' if nassign > 1 else ''}")
        if ncomb:
            bits.append(f"{ncomb} combinational block{'s' if ncomb > 1 else ''}")
        facts.append("Combinational: " + ", ".join(bits))
    if not procs and not children:
        facts.append("No logic yet: ports only")
    for en in enums:
        facts.append(f"State machine type {en['type']}: " + " → ".join(en["states"][:10]) + (" …" if len(en["states"]) > 10 else ""))
    cases = sorted({t[5:-1] for p in proc_nodes for t in p["tags"] if t.startswith("case(")})
    if cases:
        facts.append("Decodes with case on " + ", ".join(cases[:4]))
    mems = [sg for sg in signals if sg["mem"]]
    for sg in mems[:3]:
        facts.append(f"Storage: {sg['name']} {sg['width'] or '[0:0]'} × {sg['mem']}")
    if children:
        sub = {}
        for c in children:
            sub[c["type"]] = sub.get(c["type"], 0) + 1
        facts.append("Instantiates " + ", ".join(f"{t}{' ×' + str(n) if n > 1 else ''}" for t, n in sub.items()))
    if any(c["gen"] for c in children):
        facts.append("Uses generate: some blocks are built per bit / per parameter")
    if guards:
        facts.append(f"Parameter guard: stops elaboration on a bad parameter ({len(guards)} check{'s' if len(guards) > 1 else ''})")
    if funcs:
        facts.append("Helpers: " + ", ".join(f"{k} {n}" for k, n, *_ in funcs))
    if any("prints" in p["tags"] for p in proc_nodes):
        facts.append("Prints to the simulation log")

    return {
        "id": slug("m", name), "name": name, "kind": ukind, "lang": "hdl", "file": rel,
        "line": line_of(text, s), "end": line_of(text, e), "doc": doc, "purpose": purpose_of(doc, name),
        "params": params, "ports": ports, "insts": children, "procs": proc_nodes,
        "signals": signals, "enums": enums, "facts": facts,
    }


def wire_hdl(units):
    """Turn instance connections + processes into nodes and edges, now that every module's ports are known."""
    by_name = {}
    for u in units:
        if u["kind"] in ("module", "testbench", "interface"):
            by_name.setdefault(u["name"], u)
    used_by = {}
    for v in units:
        for c in v.get("insts", []):
            used_by.setdefault(c["type"], set()).add(v["id"])
    for u in units:
        if "insts" not in u:
            continue
        u["usedBy"] = sorted(used_by.get(u["name"], ()))
        ports = {p["name"]: p for p in u["ports"]}
        nets = set(ports) | {s["name"] for s in u["signals"]}
        nodes, endpoints = [], {}  # net -> list of (node, pin, role) role: drv|load|io

        def touch(net, node, pin, role):
            endpoints.setdefault(net, []).append((node, pin, role))

        for c in u["insts"]:
            ref = by_name.get(c["type"])
            child_ports = ref["ports"] if ref else []
            pins = []
            if c["prim"]:
                # primitive gates: first terminal is the output
                for idx, cn in enumerate(c["conns"]):
                    pins.append({"name": "out" if idx == 0 else f"in{idx}", "dir": "out" if idx == 0 else "in",
                                 "width": "", "expr": cn["expr"]})
            else:
                star = any(cn["port"] == "*" for cn in c["conns"])
                given = {}
                for cn in c["conns"]:
                    if isinstance(cn["port"], int):
                        if cn["port"] < len(child_ports):
                            given[child_ports[cn["port"]]["name"]] = cn["expr"]
                        else:
                            given[f"p{cn['port']}"] = cn["expr"]
                    elif cn["port"] != "*":
                        given[cn["port"]] = cn["expr"]
                for cp in child_ports:
                    expr = given.pop(cp["name"], cp["name"] if star else None)
                    pins.append({"name": cp["name"], "dir": cp["dir"], "width": cp["width"],
                                 "expr": expr if expr is not None else ""})
                for pname, expr in given.items():   # unknown module: guess direction
                    pins.append({"name": pname, "dir": "in", "width": "", "expr": expr, "guess": True})
            nid = slug("i", c["name"])
            node = {"id": nid, "kind": "inst", "name": c["name"], "type": c["type"],
                    "ref": ref["id"] if ref else None, "pins": [], "line": c["line"], "end": c["end"],
                    "gen": c["gen"], "array": c["array"], "params": c["params"], "prim": c["prim"]}
            for p in pins:
                node["pins"].append({"name": p["name"], "dir": p["dir"], "width": p["width"],
                                     "expr": p["expr"], "guess": p.get("guess", False)})
                expr = p["expr"] or ""
                bare = re.fullmatch(r"[A-Za-z_]\w*", expr.strip())
                for n in idents(expr):
                    if n in nets or bare:   # bare names may be implicit nets
                        role = {"in": "load", "out": "drv", "inout": "io"}[p["dir"]]
                        touch(n, nid, p["name"], role)
            nodes.append(node)

        for i, p in enumerate(u["procs"]):
            nid = f"p{i}"
            node = {"id": nid, "kind": "proc", "role": p["role"], "name": p["label"], "pins": [],
                    "line": p["line"], "end": p["end"], "tags": p["tags"], "code": p.get("code", ""),
                    "gen": p.get("gen", "")}
            for r in p["reads"]:
                node["pins"].append({"name": r, "dir": "in", "width": (ports.get(r) or {}).get("width", "")})
                touch(r, nid, r, "load")
            for w in p["writes"]:
                node["pins"].append({"name": w, "dir": "out", "width": (ports.get(w) or {}).get("width", "")})
                touch(w, nid, w, "init" if p["role"] == "init" else "drv")
            nodes.append(node)

        for pn, p in ports.items():
            role = {"in": "drv", "out": "load", "inout": "io"}[p["dir"]]
            touch(pn, "@", pn, role)

        widths = {p["name"]: p["width"] for p in u["ports"]}
        widths.update({s["name"]: s["width"] for s in u["signals"]})
        edges = []
        for net, eps in endpoints.items():
            drv = [e for e in eps if e[2] == "drv"]
            if not drv:
                drv = [e for e in eps if e[2] == "init"]
            eps = [e for e in eps if e[2] != "init" or e in drv]
            load = [e for e in eps if e[2] == "load"]
            io = [e for e in eps if e[2] == "io"]
            if not drv and not io and load and net not in ports:
                # driven from somewhere we cannot see (task, hierarchical ref): show the net itself
                hid = slug("h", net)
                nodes.append({"id": hid, "kind": "hub", "name": net, "pins": [], "width": widths.get(net, ""), "free": True})
                for nd, pin, role in load:
                    edges.append({"a": [hid, ""], "b": [nd, pin], "net": net, "bus": bool(widths.get(net))})
                continue
            if len(eps) < 2:
                continue
            bus = bool(widths.get(net))
            if io and len(eps) > 2 or len(drv) > 1:
                hid = slug("h", net)
                nodes.append({"id": hid, "kind": "hub", "name": net, "pins": [], "width": widths.get(net, "")})
                for nd, pin, role in drv:
                    edges.append({"a": [nd, pin], "b": [hid, ""], "net": net, "bus": bus})
                for nd, pin, role in load:
                    edges.append({"a": [hid, ""], "b": [nd, pin], "net": net, "bus": bus})
                for nd, pin, role in io:
                    edges.append({"a": [nd, pin], "b": [hid, ""], "net": net, "bus": bus, "io": True})
                continue
            srcs = drv or io[:1]
            dsts = load + (io[1:] if not drv else io)
            for a in srcs:
                for b in dsts:
                    if a[:2] != b[:2]:
                        edges.append({"a": list(a[:2]), "b": list(b[:2]), "net": net, "bus": bus})
        u["children"] = nodes
        u["edges"] = edges
    for u in units:
        u.pop("insts", None)
        u.pop("procs", None)


# ----------------------------------------------------------------------------
# Python
# ----------------------------------------------------------------------------
def py_unparse(node) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return "?"


def parse_py_file(path: Path, rel: str, text: str, pkg_classes: set[str]):
    try:
        tree = ast.parse(text)
    except SyntaxError as e:
        return [{"id": slug("f", rel), "name": rel, "kind": "pymodule", "lang": "py", "file": rel, "line": 1,
                 "end": text.count("\n") + 1, "doc": "", "purpose": f"Could not parse: {e}", "params": [],
                 "ports": [], "children": [], "edges": [], "signals": [], "facts": []}]
    units = []
    modname = rel[:-3].replace("/", ".").replace("\\", ".")
    mod_doc = ast.get_docstring(tree) or ""
    imports = []
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            imports.append({"from": ("." * n.level) + (n.module or ""), "names": [a.name for a in n.names]})
        elif isinstance(n, ast.Import):
            for a in n.names:
                imports.append({"from": a.name, "names": []})

    funcs, classes = [], []
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.append(n)
        elif isinstance(n, ast.ClassDef):
            classes.append(n)

    for c in classes:
        units.append(parse_py_class(c, rel, modname, text, pkg_classes))

    # module unit: functions as process nodes, classes as instance nodes
    children = []
    for c in classes:
        children.append({"id": slug("c", c.name), "kind": "inst", "name": c.name, "type": "class",
                         "ref": slug("c", modname, c.name), "pins": [], "line": c.lineno, "end": c.end_lineno})
    for f in funcs:
        args = [a.arg for a in f.args.args]
        rets = any(isinstance(x, ast.Return) and x.value is not None for x in ast.walk(f))
        children.append({"id": slug("f", f.name), "kind": "proc", "role": "func", "name": f.name + "()",
                         "pins": [{"name": a, "dir": "in", "width": ""} for a in args] +
                                 ([{"name": "return", "dir": "out", "width": ""}] if rets else []),
                         "line": f.lineno, "end": f.end_lineno, "tags": [],
                         "code": (ast.get_docstring(f) or "").split("\n")[0]})
    # call edges between module-level functions and classes in this file
    local = {f.name: slug("f", f.name) for f in funcs}
    local.update({c.name: slug("c", c.name) for c in classes})
    edges, seen = [], set()
    for f in funcs + classes:
        src = local[f.name]
        for x in ast.walk(f):
            if isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id in local and local[x.func.id] != src:
                key = (src, local[x.func.id])
                if key not in seen:
                    seen.add(key)
                    edges.append({"a": [src, ""], "b": [local[x.func.id], ""], "net": "calls", "bus": False, "rel": True})
    consts = []
    for n in tree.body:
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            nm = n.targets[0].id
            if nm.isupper() or nm[0].isupper():
                consts.append({"name": nm, "value": py_unparse(n.value)[:60], "local": False})
    facts = []
    if classes:
        facts.append("Defines " + ", ".join(c.name for c in classes))
    if funcs:
        facts.append("Functions: " + ", ".join(f.name + "()" for f in funcs))
    rel_imp = [i for i in imports if i["from"].startswith(".")]
    if rel_imp:
        facts.append("Uses from this package: " + "; ".join(f"{i['from']} → {', '.join(i['names']) or '*'}" for i in rel_imp))
    ext = sorted({i["from"].split(".")[0] for i in imports if not i["from"].startswith(".")})
    if ext:
        facts.append("External: " + ", ".join(ext))
    units.insert(0, {
        "id": slug("f", modname), "name": Path(rel).name, "kind": "pymodule", "lang": "py", "file": rel,
        "line": 1, "end": text.count("\n") + 1, "doc": mod_doc, "purpose": purpose_of(mod_doc, Path(rel).name),
        "params": consts, "ports": [], "children": children, "edges": edges, "signals": [], "facts": facts,
        "imports": imports, "modname": modname,
    })
    return units


def parse_py_class(c: ast.ClassDef, rel, modname, text, pkg_classes):
    doc = ast.get_docstring(c) or ""
    bases = [py_unparse(b) for b in c.bases]
    signals, methods, attrs, ports = [], [], {}, []
    init = None
    for n in c.body:
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call):
            fn = py_unparse(n.value.func)
            if fn.split(".")[-1] in ("Signal", "pyqtSignal"):
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        signals.append({"name": t.id, "args": ", ".join(py_unparse(a) for a in n.value.args),
                                        "line": n.lineno})
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            methods.append(n)
            if n.name == "__init__":
                init = n
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            attrs[n.target.id] = {"type": py_unparse(n.annotation), "line": n.lineno,
                                  "default": py_unparse(n.value) if n.value else ""}
    is_dataclass = any("dataclass" in py_unparse(d) for d in c.decorator_list)
    if init:
        for a in init.args.args[1:]:
            ports.append({"name": a.arg, "dir": "in", "width": "", "type": "ctor"})
    elif is_dataclass:
        for k, v in attrs.items():
            ports.append({"name": k, "dir": "in", "width": "", "type": "field"})
    for m in methods:
        if m.name.startswith("_"):
            continue
        rets = any(isinstance(x, ast.Return) and x.value is not None for x in ast.walk(m))
        args = [a.arg for a in m.args.args[1:]]
        sig = f"{m.name}({', '.join(args)})"
        is_prop = any(py_unparse(d) == "property" for d in m.decorator_list)
        ports.append({"name": m.name + ("" if is_prop else "()"), "dir": "out" if rets else "in", "width": "",
                      "type": "property" if is_prop else ("query" if rets else "command"), "note": sig,
                      "line": m.lineno})
    for sg in signals:
        ports.append({"name": sg["name"], "dir": "out", "width": "", "type": "signal",
                      "note": f"Signal({sg['args']})", "line": sg["line"]})

    # composition: self.x = Something(...)
    owned = {}
    for m in methods:
        for x in ast.walk(m):
            if isinstance(x, ast.Assign) and isinstance(x.value, ast.Call):
                for t in x.targets:
                    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                        fn = py_unparse(x.value.func)
                        short = fn.split(".")[-1]
                        if short[:1].isupper():
                            owned[t.attr] = {"cls": short, "line": x.lineno,
                                             "args": [py_unparse(a) for a in x.value.args][:4]}
            if isinstance(x, ast.Assign):
                for t in x.targets:
                    if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self":
                        attrs.setdefault(t.attr, {"type": "", "line": x.lineno, "default": ""})

    # local variables that hold objects passed around: v = Cls(...); also self.x = local
    local_objs = {}
    for m in methods:
        for x in ast.walk(m):
            if isinstance(x, ast.Assign) and isinstance(x.value, ast.Call) and len(x.targets) == 1 and isinstance(x.targets[0], ast.Name):
                short = py_unparse(x.value.func).split(".")[-1]
                if short in pkg_classes:
                    local_objs[x.targets[0].id] = short

    nodes, edges = [], []
    node_of = {}
    for attr, info in owned.items():
        if info["cls"] not in pkg_classes:
            continue
        nid = slug("o", attr)
        node_of[attr] = nid
        nodes.append({"id": nid, "kind": "inst", "name": "self." + attr, "type": info["cls"], "ref": None,
                      "pins": [], "line": info["line"], "end": info["line"], "args": info["args"]})
    # signal wiring: <src>.<sig>.connect(<dst>)
    pr_in = {}

    def endpoint(expr):
        """('node', 'pin') for an expression like self.scene.changed or self.refresh."""
        parts = expr.split(".")
        if parts[0] == "self" and len(parts) == 2:
            return ("@", parts[1])
        if parts[0] == "self" and len(parts) >= 3 and parts[1] in node_of:
            return (node_of[parts[1]], ".".join(parts[2:]))
        return None

    for m in methods:
        for x in ast.walk(m):
            if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute) and x.func.attr == "connect" and x.args:
                src = py_unparse(x.func.value)
                dst_node = x.args[0]
                dst = py_unparse(dst_node)
                a = endpoint(src)
                if isinstance(dst_node, ast.Lambda):
                    inner = [py_unparse(y.func) for y in ast.walk(dst_node.body) if isinstance(y, ast.Call)]
                    b = endpoint(inner[0]) if inner else None
                else:
                    b = endpoint(dst)
                if b and b[0] != "@" and not b[1].endswith("()"):
                    b = (b[0], b[1] + "()")
                if a and b:
                    edges.append({"a": list(a), "b": list(b), "net": a[1] + " → " + b[1], "bus": False, "sig": True})
            # calls into children: self.x.method(...)
            if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute):
                chain = py_unparse(x.func).split(".")
                if len(chain) == 3 and chain[0] == "self" and chain[1] in node_of and chain[2] != "connect":
                    pr_in.setdefault(node_of[chain[1]], set()).add(chain[2])
    # pins for children from usage
    for nd in nodes:
        used = sorted(pr_in.get(nd["id"], set()))
        for u in used[:8]:
            nd["pins"].append({"name": u + "()", "dir": "in", "width": ""})
        if len(used) > 8:
            nd["pins"].append({"name": f"+{len(used) - 8} more", "dir": "in", "width": ""})
    for e in edges:
        for side, d in (("a", "out"), ("b", "in")):
            nid, pin = e[side]
            if nid == "@":
                continue
            nd = next(n for n in nodes if n["id"] == nid)
            if not any(p["name"] == pin for p in nd["pins"]):
                nd["pins"].append({"name": pin, "dir": d, "width": ""})
    # parent pins referenced by edges but not public (e.g. self._refresh)
    pnames = {p["name"].rstrip("()") for p in ports}
    for e in edges:
        for side, d in (("a", "in"), ("b", "out")):
            nid, pin = e[side]
            if nid == "@" and pin not in pnames:
                pass
    # edges that end on "@" pins: point at the method port name
    for e in edges:
        for side in ("a", "b"):
            nid, pin = e[side]
            if nid == "@":
                cand = [p["name"] for p in ports if p["name"].rstrip("()") == pin.rstrip("()")]
                e[side] = ["@", cand[0]] if cand else ["@self", pin]
    # private handlers get a pseudo node "self" so wiring still shows
    if any(e["a"][0] == "@self" or e["b"][0] == "@self" for e in edges):
        selfnode = {"id": "self", "kind": "proc", "role": "func", "name": "own handlers", "pins": [],
                    "line": c.lineno, "end": c.lineno, "tags": [], "code": ""}
        for e in edges:
            for side, d in (("a", "out"), ("b", "in")):
                if e[side][0] == "@self":
                    pin = e[side][1]
                    e[side] = ["self", pin]
                    if not any(p["name"] == pin for p in selfnode["pins"]):
                        selfnode["pins"].append({"name": pin, "dir": d, "width": ""})
        nodes.append(selfnode)
    # composition edges (ownership), drawn as relation lines from the frame
    facts = []
    if bases:
        facts.append("Inherits " + ", ".join(bases))
    cmds = [p for p in ports if p["type"] == "command"]
    qs = [p for p in ports if p["type"] in ("query", "property")]
    if cmds:
        facts.append(f"{len(cmds)} command method{'s' if len(cmds) > 1 else ''} (change state, return nothing)")
    if qs:
        facts.append(f"{len(qs)} query method{'s' if len(qs) > 1 else ''} (return a value)")
    if signals:
        facts.append("Emits " + ", ".join(s["name"] for s in signals))
    if owned:
        facts.append("Owns " + ", ".join(f"{k}: {v['cls']}" for k, v in owned.items()))
    priv = [m.name for m in methods if m.name.startswith("_") and not m.name.startswith("__")]
    if priv:
        facts.append("Internal helpers: " + ", ".join(priv[:10]) + (" …" if len(priv) > 10 else ""))
    state = [{"name": k, "width": "", "mem": "", "type": v["type"]} for k, v in attrs.items() if k not in owned]
    return {
        "id": slug("c", modname, c.name), "name": c.name, "kind": "class", "lang": "py", "file": rel,
        "line": c.lineno, "end": c.end_lineno, "doc": doc, "purpose": purpose_of(doc, c.name),
        "params": [], "ports": ports, "children": nodes, "edges": edges, "signals": state,
        "facts": facts, "bases": bases, "owned": owned,
    }


def resolve_py(units, pkg_classes):
    """Point child nodes at class ids, and link module-level import edges for the project overview."""
    cls_id = {}
    for u in units:
        if u["kind"] == "class":
            cls_id.setdefault(u["name"], u["id"])
    for u in units:
        for n in u.get("children", []):
            if n["kind"] == "inst" and n.get("type") in cls_id and not n.get("ref"):
                n["ref"] = cls_id[n["type"]]
        if u["kind"] == "class":
            u["usedBy"] = sorted({v["id"] for v in units if v["kind"] == "class" and
                                  any(o["cls"] == u["name"] for o in v.get("owned", {}).values())})


# ----------------------------------------------------------------------------
# C++ headers
# ----------------------------------------------------------------------------
def parse_cpp_file(path: Path, rel: str, text: str):
    clean = blank(text)
    units = []
    for m in re.finditer(r"\b(class|struct)\s+([A-Za-z_]\w*)\s*(?:final\s*)?(?::\s*([^{;]*))?\{", clean):
        if re.match(r"\s*enum", clean[max(0, m.start() - 6):m.start()]):
            continue
        k = clean.find("{", m.start())
        e = match_paren(clean, k, "{", "}")
        body = clean[k + 1:e]
        kind = m.group(1)
        access = "public" if kind == "struct" else "private"
        ports, fields = [], []
        # remove nested braces (inline bodies)
        flat, depth = [], 0
        for ch in body:
            if ch == "{":
                depth += 1
                if depth == 1:
                    flat.append(";")
                continue
            if ch == "}":
                depth -= 1
                continue
            if depth == 0:
                flat.append(ch)
        flat = "".join(flat)
        for stmt in re.split(r";|(?<=:)(?=\s)", flat):
            st = squash(stmt)
            am = re.match(r"^(public|private|protected)\s*:", st)
            if am:
                access = am.group(1)
                st = st[am.end():].strip()
                if not st:
                    continue
            if not st or st.startswith(("friend", "using", "typedef", "static_assert")):
                continue
            fm = re.match(r"^(?:(?:static|virtual|inline|explicit|constexpr)\s+)*(.*?)\b([A-Za-z_~]\w*)\s*\((.*)\)\s*(const)?.*$", st)
            if fm and "=" not in st.split("(")[0]:
                ret, name, args = fm.group(1).strip(), fm.group(2), fm.group(3)
                if access != "public":
                    continue
                if name == m.group(2) or name.startswith("~"):
                    ports.append({"name": "ctor(" + squash(args) + ")", "dir": "in", "width": "", "type": "ctor"})
                    continue
                isvoid = ret in ("void", "") or ret.endswith("void")
                isbool_action = ret == "bool" and not fm.group(4) and not name.startswith(("is", "has", "exists"))
                d = "in" if (isvoid or isbool_action) else "out"
                ports.append({"name": name + "()", "dir": d, "width": "", "type": ("const query" if fm.group(4) else ("command" if d == "in" else "query")),
                              "note": f"{ret} {name}({squash(args)})" + (" const" if fm.group(4) else "")})
            else:
                vm = re.match(r"^(.*?)\b([A-Za-z_]\w*)\s*(?:=.*)?$", st)
                if vm and vm.group(1).strip():
                    fields.append({"name": vm.group(2), "width": "", "mem": "", "type": vm.group(1).strip(),
                                   "access": access})
        doc = doc_before(text, m.start())
        facts = []
        if m.group(3):
            facts.append("Inherits " + squash(m.group(3)))
        if fields:
            pub = [f for f in fields if f["access"] == "public"]
            prv = [f for f in fields if f["access"] != "public"]
            if pub:
                facts.append("Data: " + ", ".join(f"{f['name']}" for f in pub))
            if prv:
                facts.append("Private state: " + ", ".join(f"{f['name']}" for f in prv))
        if ports:
            facts.append(f"{sum(1 for p in ports if p['dir'] == 'in')} commands in, {sum(1 for p in ports if p['dir'] == 'out')} queries out")
        units.append({
            "id": slug("x", rel, m.group(2)), "name": m.group(2), "kind": kind, "lang": "cpp", "file": rel,
            "line": line_of(text, m.start()), "end": line_of(text, e), "doc": doc,
            "purpose": purpose_of(doc, m.group(2)), "params": [], "ports": ports, "children": [], "edges": [],
            "signals": fields, "facts": facts,
        })
    for m in re.finditer(r"\benum\s+(?:class\s+)?([A-Za-z_]\w*)\s*(?::\s*[\w:]+)?\s*\{([^}]*)\}", clean):
        lits = [x.strip().split("=")[0].strip() for x in m.group(2).split(",") if x.strip()]
        units.append({
            "id": slug("x", rel, m.group(1)), "name": m.group(1), "kind": "constants", "lang": "cpp", "file": rel,
            "line": line_of(text, m.start()), "end": line_of(text, m.end()), "doc": "", "purpose": "Enumeration",
            "params": [{"name": l, "value": "", "local": False} for l in lits], "ports": [], "children": [],
            "edges": [], "signals": [], "facts": [f"{len(lits)} values: " + ", ".join(lits)],
        })
    # uses between classes in the same header
    names = {u["name"]: u["id"] for u in units if u["kind"] in ("class", "struct")}
    for u in units:
        for f in u.get("signals", []):
            for nm, uid in names.items():
                if nm != u["name"] and re.search(r"\b%s\b" % nm, f["type"]):
                    u.setdefault("uses", set()).add(uid)
        if "uses" in u:
            u["uses"] = sorted(u["uses"])
    return units


# ----------------------------------------------------------------------------
# Project overview + driver
# ----------------------------------------------------------------------------
def overview(project_name, units):
    """One synthetic unit whose children are the top-level things, wired by 'instantiates' / 'imports'."""
    nodes, edges = [], []
    hdl_mods = [u for u in units if u["lang"] == "hdl" and u["kind"] in ("module", "testbench", "interface")]
    py_mods = [u for u in units if u["kind"] == "pymodule"]
    cpp = [u for u in units if u["lang"] == "cpp" and u["kind"] in ("class", "struct")]
    for u in hdl_mods:
        nodes.append({"id": u["id"], "kind": "inst", "name": u["name"], "type": u["kind"], "ref": u["id"],
                      "pins": [], "file": u["file"]})
    seen = set()
    for u in hdl_mods:
        for c in u["children"]:
            if c["kind"] == "inst" and c.get("ref") and (u["id"], c["ref"]) not in seen:
                seen.add((u["id"], c["ref"]))
                n = sum(1 for x in u["children"] if x.get("ref") == c["ref"])
                edges.append({"a": [u["id"], ""], "b": [c["ref"], ""], "net": f"×{n}" if n > 1 else "", "rel": True})
    modid = {}
    for u in py_mods:
        nodes.append({"id": u["id"], "kind": "inst", "name": u["file"], "type": "file", "ref": u["id"], "pins": []})
        modid[u["modname"]] = u["id"]
    for u in py_mods:
        pkg = u["modname"].rsplit(".", 1)[0] if "." in u["modname"] else ""
        for imp in u["imports"]:
            f = imp["from"]
            if f.startswith("."):
                lvl = len(f) - len(f.lstrip("."))
                base = pkg.split(".") if pkg else []
                base = base[:len(base) - (lvl - 1)] if lvl > 1 else base
                target = ".".join(base + ([f.lstrip(".")] if f.lstrip(".") else []))
            else:
                target = f
            cands = [target] + [target + "." + n for n in imp["names"]]
            for t in cands:
                if t in modid and modid[t] != u["id"]:
                    edges.append({"a": [u["id"], ""], "b": [modid[t], ""], "net": ", ".join(imp["names"][:3]) +
                                  (" …" if len(imp["names"]) > 3 else ""), "rel": True})
                    break
    for u in cpp:
        nodes.append({"id": u["id"], "kind": "inst", "name": u["name"], "type": "C++ " + u["kind"], "ref": u["id"], "pins": []})
        for uid in u.get("uses", []):
            edges.append({"a": [u["id"], ""], "b": [uid, ""], "net": "has", "rel": True})
    langs = sorted({u["lang"] for u in units})
    facts = [f"{len(units)} blocks parsed from {len({u['file'] for u in units})} files"]
    if hdl_mods:
        tops = [u["name"] for u in hdl_mods if not u.get("usedBy")]
        facts.append("Top-level (not instantiated anywhere): " + ", ".join(tops))
    if py_mods:
        facts.append(f"{len(py_mods)} Python modules, {sum(1 for u in units if u['kind'] == 'class')} classes")
    if cpp:
        facts.append(f"{len(cpp)} C++ classes/structs")
    return {"id": "overview", "name": project_name, "kind": "project", "lang": ",".join(langs), "file": "",
            "line": 0, "end": 0, "doc": "", "purpose": "How the pieces of this project relate. Click any block to open it.",
            "params": [], "ports": [], "children": nodes, "edges": edges, "signals": [], "facts": facts}


def walk(root: Path):
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith("."))
        for f in sorted(fns):
            yield Path(dp) / f


def build_project(root: Path, name: str | None = None):
    root = root.resolve()
    files, units = {}, []
    paths = [p for p in walk(root) if p.suffix in HDL_SUFFIX | PY_SUFFIX | CPP_SUFFIX]
    pkg_classes = set()
    for p in paths:
        if p.suffix in PY_SUFFIX:
            try:
                for n in ast.parse(p.read_text(errors="replace")).body:
                    if isinstance(n, ast.ClassDef):
                        pkg_classes.add(n.name)
            except SyntaxError:
                pass
    for p in paths:
        rel = p.relative_to(root).as_posix()
        if p.name == Path(__file__).name:
            continue
        text = p.read_text(errors="replace")
        try:
            if p.suffix in HDL_SUFFIX:
                got = parse_hdl_file(p, rel, text)
            elif p.suffix in PY_SUFFIX:
                got = parse_py_file(p, rel, text, pkg_classes)
            else:
                got = parse_cpp_file(p, rel, text)
        except Exception as ex:  # keep going; show the problem in the viewer
            print(f"blockmap: {rel}: {ex!r}", file=sys.stderr)
            got = []
        if got:
            files[rel] = text
            units += got
    # unique ids
    seen = {}
    for u in units:
        if u["id"] in seen:
            seen[u["id"]] += 1
            u["id"] = f"{u['id']}-{seen[u['id']]}"
        else:
            seen[u["id"]] = 1
    wire_hdl(units)
    resolve_py(units, pkg_classes)
    units.insert(0, overview(name or root.name, units))
    return {"name": name or root.name, "root": root.name, "units": units, "files": files}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("roots", nargs="+", type=Path, help="source trees (one project each)")
    ap.add_argument("-o", "--out", type=Path, default=Path("blockmap.html"))
    ap.add_argument("--json", type=Path, help="also write the parsed model as JSON")
    ap.add_argument("--title", default=None)
    ap.add_argument("--name", action="append", default=[], help="display name per root, in order")
    a = ap.parse_args(argv)
    projects = []
    for i, r in enumerate(a.roots):
        projects.append(build_project(r, a.name[i] if i < len(a.name) else None))
    data = {"projects": projects}
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    tpl = (Path(__file__).with_name("blockmap_viewer.html")).read_text()
    title = a.title or "Block map: " + ", ".join(p["name"] for p in projects)
    html = tpl.replace("__TITLE__", title.replace("<", "&lt;")).replace("__DATA__", payload)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(html)
    if a.json:
        a.json.write_text(json.dumps(data, indent=1))
    n = sum(len(p["units"]) - 1 for p in projects)
    print(f"blockmap: {n} blocks from {sum(len(p['files']) for p in projects)} files -> {a.out}")


if __name__ == "__main__":
    main()
