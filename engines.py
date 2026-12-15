"""Inference engines a launcher can start, and the options each one actually takes.

Each engine reads its option list from the program itself (its --help, and for Strata the engine file), so the
launcher editor offers only real settings and checks their values. To add an engine, subclass `Engine` (set `id`,
`label`, `matches` and `read_options`) and add an instance to `ENGINES`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
from dataclasses import dataclass, field

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NUMBER = re.compile(r"-?(\d+\.?\d*|\.\d+)([eE]-?\d+)?")
NUMERIC_PLACEHOLDERS = {"N", "F", "P", "S", "U", "K", "G", "ID", "SCALE", "SEED", "NUM", "INT", "FLOAT", "INDEX",
                        "PORT", "SECONDS", "MIB", "GIB"}
PATH_WORDS = ("PATH", "FILE", "FNAME", "DIR", "SHARD", "FOLDER")


@dataclass
class Option:
    names: tuple[str, ...]
    kind: str = "flag"  # flag | number | choice | choices (a comma list of them) | path | text | any (known by name only)
    placeholder: str = ""
    choices: tuple[str, ...] = ()
    words: tuple[str, ...] = ()  # words a number option also takes ('auto', 'all')
    optional: bool = False  # the value can be left out
    nargs: int = 0
    help: str = ""

    @property
    def name(self) -> str:
        longs = [n for n in self.names if n.startswith("--")]
        return max(longs, key=len) if longs else self.names[0]

    @property
    def folder(self) -> bool:
        return "DIR" in self.placeholder.upper() or "FOLDER" in self.placeholder.upper()

    def problem(self, flag: str, value: str) -> str:
        """Why `flag value` isn't valid for this option, or ""."""
        v = value.strip()
        if self.kind == "flag":
            return f"{flag} is an on/off setting and takes no value" if v else ""
        if self.kind == "any":
            return ""
        if not v:
            return "" if self.optional else f"{flag} needs a value ({self.placeholder or 'text'})"
        if self.kind == "number":
            parts = v.split() if self.nargs > 1 else [v]
            for p in parts:
                if not NUMBER.fullmatch(p) and p.lower().strip("'\"") not in self.words:
                    extra = f" or {', '.join(self.words)}" if self.words else ""
                    return f"{flag} takes a number{extra}, not “{p}”"
        elif self.kind == "choice":
            if v.strip('"') not in self.choices:
                return f"{flag} takes one of: {', '.join(self.choices)}"
        elif self.kind == "choices":
            bad = [c for c in v.strip('"').split(",") if c.strip() not in self.choices]
            if bad:
                return f"{flag} takes a comma list of: {', '.join(self.choices)} (not {bad[0]})"
        elif self.kind == "path":
            p = v.strip('"')
            if re.match(r"^[A-Za-z]:[\\/]", p) and not os.path.exists(p):
                return f"File not found: {p}"
        return ""


@dataclass
class Catalog:
    options: list[Option]
    source: str = ""
    by_name: dict[str, Option] = field(default_factory=dict)

    def __post_init__(self):
        self.by_name = {n: o for o in self.options for n in o.names}

    def find(self, flag: str) -> Option | None:
        return self.by_name.get(flag)

    def check(self, flag: str, value: str, engine_label: str) -> str:
        opt = self.find(flag)
        if opt is None:
            return f"{flag} isn't a {engine_label} setting"
        return opt.problem(flag, value)

    def names(self) -> list[str]:
        return sorted({o.name for o in self.options}, key=lambda n: n.lstrip("-").lower())

    def to_json(self) -> dict:
        return {"source": self.source, "options": [o.__dict__ for o in self.options]}

    @classmethod
    def from_json(cls, data: dict) -> "Catalog":
        opts = []
        for d in data.get("options") or []:
            d = dict(d)
            for k in ("names", "choices", "words"):
                d[k] = tuple(d.get(k) or ())
            opts.append(Option(**d))
        return cls(opts, data.get("source") or "")


def classify(placeholder: str, help_text: str) -> dict:
    """An option's kind from the placeholder its --help shows (N, PATH, on|off ...) and its description."""
    ph = placeholder.strip()
    if not ph:
        return {"kind": "flag", "nargs": 0}
    optional = ph.startswith("[") and ph.endswith("]")
    core = ph.strip("[]<>")
    tokens = ph.split()
    nargs = len(tokens) if len(tokens) > 1 and all(re.fullmatch(r"[A-Z][A-Z0-9_]*", t) for t in tokens) else 1
    words = tuple(dict.fromkeys(w.lower() for w in re.findall(r"'([A-Za-z]+)'", help_text)))
    out = {"optional": optional, "nargs": nargs, "placeholder": ph}
    allowed = re.search(r"allowed values:\s*([\w.+-]+(?:,\s*[\w.+-]+)+)", help_text)
    if re.fullmatch(r"-?\d+\s*\.\.\.\s*-?\d+", core):
        return {**out, "kind": "number"}
    if "|" in core and all(re.fullmatch(r"[\w.+:-]+", c) for c in core.split("|")):
        choices = tuple(core.split("|"))
        if all(NUMBER.fullmatch(c) for c in choices) and len(choices) == 2 and set(choices) == {"0", "1"}:
            return {**out, "kind": "choice", "choices": choices}
        return {**out, "kind": "choice", "choices": choices}
    if "," in core and all(re.fullmatch(r"[a-z][\w.+-]*", c) for c in core.split(",")):
        return {**out, "kind": "choices", "choices": tuple(core.split(","))}
    if allowed:
        return {**out, "kind": "choice", "choices": tuple(c.strip() for c in allowed.group(1).split(","))}
    if all(t.strip("[]<>") in NUMERIC_PLACEHOLDERS or re.fullmatch(r"N\d", t) for t in tokens):
        return {**out, "kind": "number", "words": words}
    if any(w in ph.upper() for w in PATH_WORDS):
        return {**out, "kind": "path"}
    if re.fullmatch(r"[a-z0-9_.]+", core) and not NUMBER.fullmatch(core):
        return {**out, "kind": "choice", "choices": (core,)}  # one spelled-out value (Strata lists one per line)
    return {**out, "kind": "text"}


def add_option(options: dict[str, Option], names: list[str], placeholder: str, help_text: str) -> None:
    """Adds an option, or merges it into one already read (Strata lists --kv once per value). An on/off pair
    (--jinja, --no-jinja) becomes two settings."""
    info = classify(placeholder, help_text)
    if info["kind"] == "flag":
        neg = [n for n in names if n.startswith("--no-")]
        if neg and len(neg) < len(names):
            add_option(options, [n for n in names if n not in neg], placeholder, help_text)
            add_option(options, neg, placeholder, "turns off: " + help_text)
            return
    old = next((options[n] for n in names if n in options), None)
    if old:
        if old.kind == "choice" and info.get("kind") == "choice":
            old.choices = tuple(dict.fromkeys(old.choices + info["choices"]))
            old.placeholder = "|".join(old.choices)
        old.help = (old.help + " " + help_text).strip()
        for n in names:
            if n not in old.names:
                old.names += (n,)
                options[n] = old
        return
    opt = Option(names=tuple(names), help=help_text.strip(), **info)
    for n in names:
        options[n] = opt


def unique(options: dict[str, Option]) -> list[Option]:
    return list({id(o): o for o in options.values()}.values())


def run_help(program: str, timeout: float = 30) -> str:
    try:
        out = subprocess.run([program, "--help"], capture_output=True, timeout=timeout, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (out.stdout + b"\n" + out.stderr).decode("utf-8", errors="replace")


class Engine:
    """One inference engine: which programs are it, and the options they take."""

    id = ""
    label = ""

    def matches(self, program: str) -> bool:
        raise NotImplementedError

    def read_options(self, program: str) -> Catalog:
        raise NotImplementedError

    # -- cached reading (in memory, and on disk keyed by the program file's size and date) --

    _lock = threading.Lock()
    _memory: dict[str, Catalog] = {}
    cache_dir = ""

    def catalog(self, program: str) -> Catalog | None:
        try:
            st = os.stat(program)
        except OSError:
            return None
        key = f"{self.id}|{os.path.normcase(os.path.abspath(program))}|{st.st_size}|{int(st.st_mtime)}|2"
        with Engine._lock:
            if key in Engine._memory:
                return Engine._memory[key]
        path = os.path.join(Engine.cache_dir, hashlib.sha1(key.encode()).hexdigest()[:16] + ".json") \
            if Engine.cache_dir else ""
        cat = None
        if path and os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    cat = Catalog.from_json(json.load(f))
            except (OSError, ValueError, TypeError):
                cat = None
        if cat is None:
            cat = self.read_options(program)
            if not cat.options:
                return None
            if path:
                try:
                    os.makedirs(Engine.cache_dir, exist_ok=True)
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(cat.to_json(), f)
                except OSError:
                    pass
        with Engine._lock:
            Engine._memory[key] = cat
        return cat


class LlamaServer(Engine):
    id = "llama-server"
    label = "llama-server"

    def matches(self, program: str) -> bool:
        return bool(re.search(r"(^|[\\/])llama-server(\.exe)?$", program.strip('"'), re.I))

    def read_options(self, program: str) -> Catalog:
        return Catalog(parse_llama_help(run_help(program)), program)


def parse_llama_help(text: str) -> list[Option]:
    """llama.cpp's --help: `-c,    --ctx-size N      description` with the description continued, indented, below."""
    options: dict[str, Option] = {}
    pending: tuple[list[str], str, list[str]] | None = None

    def flush():
        if pending:
            add_option(options, pending[0], pending[1], " ".join(pending[2]))

    for line in text.splitlines():
        if not line.strip() or line.startswith("-----"):
            continue
        if line[0] in " \t":
            if pending:
                d = line.strip()
                if not d.startswith("(env:"):
                    pending[2].append(d)
            continue
        if not line.startswith("-"):
            continue
        flush()
        norm = re.sub(r",\s+", ", ", line.rstrip())
        gap = re.search(r"\s{2,}", norm)
        head, desc = (norm[:gap.start()], norm[gap.end():]) if gap else (norm, "")
        head = head.strip()
        names, rest = [], head
        while True:
            m = re.match(r"(-{1,2}[A-Za-z][\w-]*)(,\s*|\s+|$)", rest)
            if not m:
                break
            names.append(m.group(1))
            rest = rest[m.end():]
            if not m.group(2).startswith(","):
                break
        pending = (names, rest.strip(), [desc.strip()] if desc.strip() else [])
    flush()
    return unique(options)


STRATA_HINTS = {  # options the Strata engine's --help doesn't list (it stops early), with their values
    "--serve": "", "--vram-reserve-mib": "N", "--vram-reserve-later-mib": "N", "--adapt-every": "N",
    "--adapt-swaps": "N", "--adapt-decay": "F", "--adapt-min-gain": "F", "--adapt-async": "N",
    "--expert-profile": "PATH", "--expert-profile-save": "PATH", "--expert-profile-save-every": "N",
    "--prefill": "TEXT", "--host-core": "TEXT", "--pool-workers": "N", "--pool-tasks": "N", "--pcie-frac": "F",
    "--hybrid-rows": "N", "--ram-keep-gib": "F", "--aux-cpus": "N", "--expert-slots": "N",
    "--resident-budget-gib": "F", "--ram-experts-gb": "F", "--prefill-pipe": "N", "--cpu-threads": "N",
    "--peer-reserve-mib": "N", "--expert-cache": "TEXT", "--conversation-spill-dir": "DIR", "--conversation-spill-mib": "N",
}
STRATA_HINT_TEXT = {
    "--serve": "run as a server (Strata's server adds it)",
    "--vram-reserve-mib": "graphics memory (MiB) the engine leaves free",
    "--adapt-every": "re-balance the GPU expert cache every N tokens",
    "--adapt-swaps": "experts swapped per re-balance",
    "--adapt-decay": "how fast old expert use is forgotten (0-1)",
    "--expert-profile": "the ranked expert-use profile that fills the GPU expert cache",
    "--prefill": "prompt chunk size: auto, auto:N or a number of tokens",
    "--expert-cache": "GPU expert cache slots: auto or a number",
    "--host-core": "the control thread's CPU core: first or last",
    "--pool-workers": "CPU helper threads",
    "--pcie-frac": "share of the experts read over PCIe (0-1)",
}


class StrataEngine(Engine):
    id = "strata"
    label = "Strata engine"

    def matches(self, program: str) -> bool:
        return os.path.basename(program.strip('"')).lower() == "strata.exe"

    def read_options(self, program: str) -> Catalog:
        options: dict[str, Option] = {}
        for opt in parse_strata_help(run_help(program)):
            for n in opt.names:
                options[n] = opt
        try:  # the engine's own option names: the exact strings it compares its arguments with
            with open(program, "rb") as f:
                data = f.read()
            found = {m.group(1).decode() for m in re.finditer(rb"(?<![A-Za-z0-9_-])(--[a-z][a-z0-9]*(?:-[a-z0-9]+)*)\x00",
                                                               data)}
        except OSError:
            found = set()
        for name in sorted(found | set(STRATA_HINTS)):
            if name in options:
                continue
            ph = STRATA_HINTS.get(name)
            if ph is None:
                options[name] = Option(names=(name,), kind="any", help="(the engine takes it; its --help doesn't describe it)")
            else:
                add_option(options, [name], "" if ph == "TEXT" else ph, STRATA_HINT_TEXT.get(name, ""))
                if ph == "TEXT":
                    options[name].kind, options[name].nargs, options[name].placeholder = "text", 1, "VALUE"
        return Catalog(unique(options), program)


def parse_strata_help(text: str) -> list[Option]:
    """Strata's engine --help: `  --flag PLACEHOLDER   description`, several flags on a line at times."""
    options: dict[str, Option] = {}
    last: list[tuple[list[str], str, list[str]]] = []

    def flush():
        for names, ph, desc in last:
            add_option(options, names, ph, " ".join(desc))

    for line in text.splitlines():
        if re.match(r"^\s{2,3}--", line):
            flush()
            last = []
            body = line.strip()
            parts = re.split(r"\s{2,}", body, maxsplit=1)
            head, desc = (parts[0], parts[1]) if len(parts) > 1 else (body, "")
            tokens = head.split()
            if len(parts) == 1:  # no gap: only the upper-case placeholders belong to the option
                keep = []
                for i, t in enumerate(tokens):
                    nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
                    if i > 0 and t.startswith("--") and nxt and not (nxt.startswith("--") or "|" in nxt
                                                                     or re.fullmatch(r"[A-Z0-9_:,.\[\]<>-]+", nxt)):
                        desc = " ".join(tokens[i:])  # "--pipeline-windows N --serve with ...": the text starts here
                        break
                    if t.startswith("--") or t == "/" or re.fullmatch(r"[A-Z0-9_:,.|\[\]<>-]+", t) or (
                            i > 0 and tokens[i - 1].startswith("--") and "|" in t):
                        keep.append(t)
                    else:
                        desc = " ".join(tokens[i:])
                        break
                tokens = keep
            cur = None
            for t in tokens:
                if t.startswith("--"):
                    cur = [[t], [], []]
                    last.append(cur)
                elif t != "/" and cur is not None:
                    cur[1].append(t)
            last = [(c[0], " ".join(c[1]), [desc] if desc else []) for c in last]
        elif line.startswith("    ") and last:
            last[-1][2].append(line.strip())
    flush()
    return unique(options)


ENGINES: list[Engine] = [LlamaServer(), StrataEngine()]


def engine_for(program: str) -> Engine | None:
    for e in ENGINES:
        if program and e.matches(program):
            return e
    return None


def strata_engine_exe(strata_dir: str, exe_ref: str) -> str:
    """The engine program a Strata profile's "exe" names: component:strata-q4-lite is shapes\\q4_lite\\engine\\<newest>,
    other components the main engine folder; a plain path is itself."""
    if exe_ref and not exe_ref.startswith("component:") and os.path.isfile(exe_ref):
        return exe_ref
    comp = os.path.join(strata_dir, "components")
    folders = []
    shape = re.sub(r"^component:(strata-)?", "", exe_ref or "").replace("-", "_")
    if shape:
        folders.append(os.path.join(comp, "shapes", shape, "engine"))
    folders.append(os.path.join(comp, "engine"))
    for folder in folders:
        try:
            versions = sorted((v for v in os.listdir(folder) if os.path.isfile(os.path.join(folder, v, "strata.exe"))),
                              key=lambda v: [int(x) for x in re.findall(r"\d+", v.split("-")[0])], reverse=True)
        except OSError:
            continue
        if versions:
            return os.path.join(folder, versions[0], "strata.exe")
    return ""
