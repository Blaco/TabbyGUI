"""Published benchmark results for the selected TabbyGUI model."""

import csv
import io
import json
import math
import os
import queue
import re
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
from bisect import bisect_left, bisect_right
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from tkinter import ttk
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


HF_SPACE = "https://huggingface.co/spaces/DontPlanToEnd/UGI-Leaderboard"
EQ_SITE = "https://raw.githubusercontent.com/EQ-bench/EQ-bench-site/main/"
CACHE_SECONDS = 12 * 3600
MAX_DOWNLOAD = 4 * 1024 * 1024


@dataclass(frozen=True)
class Source:
    key: str
    name: str
    page: str
    data: str
    variable: str = ""


SOURCES = (
    Source("ugi", "UGI", HF_SPACE, HF_SPACE + "/resolve/main/ugi-leaderboard-data.csv"),
    Source("eq4", "EQ-Bench 4", "https://eqbench.com/",
           EQ_SITE + "eqbench4/eqbench4_data.js", "EQBENCH4_DATA"),
    Source("eq3", "EQ-Bench 3", "https://eqbench.com/eqbench3.html",
           EQ_SITE + "eqbench3.js", "leaderboardDataEQBench3"),
    Source("writing3", "Creative Writing v3", "https://eqbench.com/creative_writing.html",
           EQ_SITE + "creative_writing.js", "leaderboardDataCreativeWritingV3"),
)


@dataclass(frozen=True)
class Run:
    name: str
    identity: str
    score: float
    score_name: str
    detail: str = ""
    writing: float | None = None
    nat_int: float | None = None
    slop: float | None = None
    willingness: float | None = None
    parameters: float | None = None
    release_date: str = ""
    political_lean: float | None = None
    model_type: str = ""
    repetition: float | None = None


@dataclass
class Snapshot:
    runs: list[Run]
    fetched_at: float = 0
    error: str = ""


def _hf_repo(url):
    try:
        parts = urlsplit(url)
        if parts.hostname != "huggingface.co":
            return ""
    except ValueError:
        return ""
    match = re.fullmatch(r"/([\w.-]+/[\w.-]+)/?", parts.path)
    return match[1] if match else ""


def _input_identity(value):
    value = (value or "").strip()
    if value.startswith(("https://", "http://")):
        return _hf_repo(value).casefold()
    if "\\" in value or value.count("/") > 1 or value.startswith((".", "/")):
        value = re.split(r"[\\/]", value.rstrip("\\/"))[-1]
    return value.casefold()


def _to_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _display_number(number):
    return f"{number:,.2f}".rstrip("0").rstrip(".")


def _csv_runs(reader, name_key, score_key, score_name, detail, metrics=None):
    if not {name_key, score_key}.issubset(reader.fieldnames or []):
        raise ValueError("Published score columns have changed.")
    runs = []
    for row in reader:
        score = _to_number(row.get(score_key))
        name = (row.get(name_key) or "").strip().lstrip("*")
        if not name or score is None:
            continue
        identity = name
        if name_key == "author/model_name":
            # UGI records configuration after the repository ID and links to
            # that same ID. Keep the full published label for each run.
            repo = _hf_repo(row.get("Model Link") or "")
            if repo and name.casefold().startswith(repo.casefold() + " ("):
                identity = repo
        runs.append(Run(name, identity, score, score_name, detail(row),
                        **(metrics(row) if metrics else {})))
    return runs


def _describe(row, fields):
    return "   ·   ".join(f"{label} {row[column]}" for column, label in fields if row.get(column))


def _ugi_metrics(row):
    def flag(key):
        return (row.get(key) or "").strip().casefold() == "true"

    # Match the publisher's classification rules and total (billions) column.
    model_type = ""
    if "Total Parameters" in row:
        if _to_number(row["Total Parameters"]) is None:
            model_type = "Proprietary"
        elif flag("Is Merged"):
            model_type = "Merge"
        elif flag("Is Foundation"):
            model_type = "Base"
        elif flag("Is Finetuned"):
            model_type = "Finetune"

    try:
        release_date = datetime.strptime(row.get("Release Date") or "", "%m/%d/%Y").date().isoformat()
    except ValueError:
        release_date = ""
    lean = _to_number((row.get("Political Lean 📋") or "").strip().rstrip("%"))
    return {
        "writing": _to_number(row.get("Writing ✍️")),
        "nat_int": _to_number(row.get("NatInt 💡")),
        "willingness": _to_number(row.get("W/10 👍")),
        "parameters": _to_number(row.get("#P")),
        "release_date": release_date,
        "political_lean": lean if lean is not None and -100 <= lean <= 100 else None,
        "model_type": model_type,
    }


def parse_source(source, payload):
    if source.key == "ugi":
        return _csv_runs(csv.DictReader(io.StringIO(payload.lstrip("\ufeff"))), "author/model_name", "UGI 🏆", "UGI",
                         lambda row: _describe(row, (
                             ("Test Date", "Tested"),
                             ("Prompt Template", "Template"),
                         )), _ugi_metrics)
    if source.key == "eq4":
        match = re.search(r"\b" + source.variable + r"\s*=\s*(?=\{)", payload)
        if not match:
            raise ValueError("Published EQ-Bench 4 data has changed.")
        data, _ = json.JSONDecoder().raw_decode(payload, match.end())
        runs = []
        for row in data["models"]:
            name = row["model"]
            score = _to_number(row.get("elo"))
            if not name or score is None:
                continue
            detail = _describe(row, (("rank", "Rank"), ("n_scenarios", "Scenarios")))
            low, high = _to_number(row.get("ci_low")), _to_number(row.get("ci_high"))
            if low is not None and high is not None:
                detail += f"   ·   95% CI {_display_number(low)}–{_display_number(high)}"
            runs.append(Run(row.get("display") or name, name, score, "Elo", detail))
        return runs
    match = re.search(r"\b" + source.variable + r"\s*=\s*`([^`]*)`", payload)
    if not match:
        raise ValueError("Published leaderboard data has changed.")
    reader = csv.DictReader(io.StringIO(match[1].lstrip()))
    if source.key == "eq3":
        return _csv_runs(reader, "model_name", "elo_norm", "Elo",
                         lambda row: _describe(row, (("rubric_0_100", "Rubric / 100"),)))
    # The writing site applies optional adjustments to its displayed rubric.
    # Elo is the stable, directly published score.
    return _csv_runs(reader, "model_name", "elo_score", "Elo", lambda row: _describe(row, (
        ("creative_writing_score", "Creative Writing v3 rubric"),
    )), lambda row: {"slop": _to_number(row.get("slop_score")),
                    "repetition": _to_number(row.get("repetition_score"))})


def fetch_source(source, cache_dir, refresh=False):
    """Return the most recent valid dataset, retaining a stale copy on failure."""
    cache_path = cache_dir / (source.key + "-v1.json")
    version = 3 if source.key == "writing3" else 2
    cached = Snapshot([])
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        cached = Snapshot([Run(**row) for row in data["runs"]], float(data["fetched_at"]))
    except (OSError, TypeError, ValueError, KeyError):
        pass
    if (cached.runs and data.get("version") == version and not refresh
            and 0 <= time.time() - cached.fetched_at < CACHE_SECONDS):
        return cached
    try:
        request = Request(source.data, headers={"User-Agent": "TabbyGUI benchmarks"})
        with urlopen(request, timeout=8) as response:
            payload = response.read(MAX_DOWNLOAD + 1)
        if len(payload) > MAX_DOWNLOAD:
            raise ValueError("Published data exceeded the download limit.")
        runs = parse_source(source, payload.decode("utf-8-sig"))
        if not runs:
            raise ValueError("The publisher returned no scores.")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        cached.error = str(exc)
        return cached
    result = Snapshot(runs, time.time())
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache_dir,
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump({**asdict(result), "version": version}, stream, ensure_ascii=False)
                stream.close()
                temporary.replace(cache_path)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError:
        # A read-only cache location must not hide successfully retrieved data.
        pass
    return result


# Remove only recognized packaging suffixes. Training variants remain part of
# the identity and never inherit scores by name similarity.
_PACKAGING_SUFFIX = re.compile(
    r"(?:[-_. ](?:exl[23]|gguf|gptq|awq|mlx|\d+(?:\.\d+)?bpw(?:[-_.]h\d+)?"
    r"|[2-8]bit|i?q[2-8]_[a-z0-9_]+|f16|fp16|bf16))$"
)

RANKING_COLUMNS = (
    ("model", "Model / configuration", 204),
    ("source", "Leaderboard", 102),
    ("parameters", "Params (B)", 70),
    ("ugi", "UGI", 52),
    ("willingness", "Willingness / 10", 43),
    ("nat_int", "Nat. Intel.", 82),
    ("writing", "Writing", 71),
    ("political_lean", "Political lean", 64),
    ("slop", "Slop", 48),
    ("repetition", "Repetition", 46),
    ("elo", "Elo", 50),
    ("model_type", "Type", 94),
    ("release_date", "Release date", 106),
)
_COLUMN_LABELS = {key: title for key, title, _ in RANKING_COLUMNS}
_SHORT_HEADERS = {"parameters": "Params", "willingness": "Will", "political_lean": "Politics", "repetition": "Rep"}
_NUMERIC_COLUMNS = {"ugi", "writing", "nat_int", "slop", "repetition", "willingness", "parameters", "elo", "political_lean"}
_SCOPES = ("Selected model", "Local library", "Online rankings")
_BOARDS = ("All leaderboards", *(source.name for source in SOURCES))
_UGI_METADATA = ("writing", "nat_int", "willingness", "parameters", "release_date", "political_lean", "model_type")
class _PublishedNames:
    """Match exact configurations and unique short names without dropping variant suffixes."""

    def __init__(self, runs):
        self.exact = {}
        self.leaves = {}
        for run in runs:
            name = run.name.casefold()
            self.exact.setdefault(name, []).append(run)
            self.leaves.setdefault(name.rsplit("/", 1)[-1], []).append(run)

    def find(self, run):
        name = run.name.casefold()
        # UGI resolved an alternate configuration to its repository. Do not
        # enrich it from the unqualified base run.
        if name != run.identity.casefold() and " (" in name:
            exact = self.exact.get(name, ())
            return exact[0] if len(exact) == 1 else None
        leaf = name.rsplit("/", 1)[-1]
        choices = self.leaves.get(leaf, ())
        if "/" in name:
            exact = self.exact.get(name, ())
            if exact:
                return exact[0] if len(exact) == 1 else None
            if any("/" in candidate.name or "/" in candidate.identity for candidate in choices):
                return None
        return choices[0] if len(choices) == 1 else None


def _ranking_values(source, run, model, method, publishers):
    values = {"model": model, "source": "C. Writing v3" if source.key == "writing3" else source.name, "match": method}
    if not run:
        return values, ""

    def related(key):
        if key == source.key:
            return run
        other = publishers[key].find(run)
        return other if other and publishers[source.key].find(other) is run else None

    values["ugi" if source.key == "ugi" else "elo"] = run.score
    ugi = related("ugi")
    writing = related("writing3")
    evidence = []
    if ugi:
        values.update((key, getattr(ugi, key)) for key in _UGI_METADATA)
        if source.key != "ugi":
            evidence.append(f"UGI metadata · {ugi.name}")
    if writing:
        values.update(slop=writing.slop,repetition=writing.repetition)
        if source.key != "writing3" and (writing.slop is not None or writing.repetition is not None):
            evidence.append(f"Creative Writing v3 metrics · {writing.name}")
    return values, "   ·   ".join(evidence)


def _display_cell(key, value):
    if value is None or value == "":
        return "—"
    if key in _NUMERIC_COLUMNS:
        return _display_number(value) + ("%" if key == "political_lean" else "")
    return value


def match_runs(runs, model_id, base_model=None):
    """Return all published configurations at the strongest available match."""
    model = _input_identity(model_id)
    base = _input_identity(base_model)
    if not model:
        return []

    def lookup(identity):
        exact = [run for run in runs
                 if identity in (run.identity.casefold(), run.name.casefold())]
        if exact:
            return exact, "Repository match" if "/" in identity else "Name match"
        leaf = identity.rsplit("/", 1)[-1]
        if "/" in identity:
            # Publishers often omit the namespace; a conflicting namespace is
            # evidence of a different model.
            same_leaf = [run for run in runs if run.identity.casefold().rsplit("/", 1)[-1] == leaf]
            candidates = [] if any("/" in run.identity for run in same_leaf) else same_leaf
        else:
            candidates = [run for run in runs
                          if run.identity.casefold().rsplit("/", 1)[-1] == leaf]
            if len({run.identity.casefold() for run in candidates}) > 1:
                candidates = []
        return candidates, "Name match"

    matched, method = lookup(model)
    if matched:
        return [(run, method) for run in matched]
    if base and base != model:
        matched, _ = lookup(base)
        if matched:
            return [(run, "Base model reference") for run in matched]
    variant = model
    while (shorter := _PACKAGING_SUFFIX.sub("", variant)) != variant:
        variant = shorter
    if variant != model:
        matched, _ = lookup(variant)
        return [(run, "Packaging name match") for run in matched]
    return []


class BenchmarkPanel(ttk.Frame):
    """Tk panel for a local model name or Hugging Face repository ID."""

    def __init__(self, parent, cache_dir=None, *, on_find_model=None, on_results_changed=None):
        super().__init__(parent, padding=10)
        app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".cache"))
        self.cache_dir = Path(cache_dir) if cache_dir else app_data / "TabbyGUI" / "benchmarks"
        self.model_id = ""
        self.base_model = None
        self.results = {}
        self.pending = set()
        self.inbox = queue.Queue()
        self.rows = {}
        self.on_find_model = on_find_model
        self.on_results_changed = on_results_changed
        self.poll_id = None
        self.detail = tk.StringVar()
        self.status = tk.StringVar()
        self.percentile_label = tk.StringVar()
        self.library = {}
        self.scope = tk.StringVar(value="Local library")
        self.board = tk.StringVar(value="All leaderboards")
        self.lookup = tk.StringVar()
        self.sort_column = None
        self.sort_descending = False
        self.layout_path = self.cache_dir / "column-layout.json"
        self.column_order = list(_COLUMN_LABELS)
        self.column_widths = {}
        self.fit_defaults = True
        self.hidden_columns = set()
        self.header_drag = None
        self.resizing = False
        self._restore_layout()

        filters = ttk.Frame(self)
        filters.pack(fill="x", pady=(8, 0))
        for var, values, width in (
            (self.scope, _SCOPES, 17),
            (self.board, _BOARDS, 20),
        ):
            combo = ttk.Combobox(filters, textvariable=var, values=values, state="readonly", width=width)
            combo.pack(side="left", padx=(0, 6))
            combo.bind("<<ComboboxSelected>>", self._change_view)
        ttk.Label(filters, text="Model lookup").pack(side="left")
        lookup = ttk.Entry(filters, textvariable=self.lookup, width=19)
        lookup.pack(side="left", fill="x", expand=True, padx=6)
        columns_button = ttk.Menubutton(filters, text="Filters")
        column_menu = tk.Menu(columns_button, tearoff=False)
        columns_button.configure(menu=column_menu)
        columns_button.pack(side="right")
        ttk.Button(filters,text="Reset view",command=self._reset_view).pack(side="right",padx=(0,6))
        self.visible_columns = {}
        for key, title, _ in RANKING_COLUMNS[1:]:
            visible = tk.BooleanVar(value=key not in self.hidden_columns)
            self.visible_columns[key] = visible
            column_menu.add_checkbutton(label=title, variable=visible, command=self._apply_visibility)

        ttk.Label(self, textvariable=self.status, wraplength=750).pack(anchor="w", pady=(6, 2))

        table = ttk.Frame(self)
        table.pack(fill="both", expand=True, pady=6)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(table, columns=tuple(_COLUMN_LABELS), show="headings", selectmode="browse", height=7)
        for key, title, width in RANKING_COLUMNS:
            self.tree.heading(key, text=_SHORT_HEADERS.get(key,title))
            self.tree.column(key, width=self.column_widths.get(key,width), minwidth=36, stretch=False,
                             anchor="e" if key in _NUMERIC_COLUMNS else "w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        y_scroll = ttk.Scrollbar(table, command=self.tree.yview)
        self.x_scroll = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        y_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=self._horizontal_range)
        self.tree.bind("<<TreeviewSelect>>", self._row_selected)
        self.tree.bind("<ButtonPress-1>", self._header_press)
        self.tree.bind("<B1-Motion>", self._header_move)
        self.tree.bind("<ButtonRelease-1>", self._header_release)
        self.tree.bind("<Configure>",lambda _: self._fit_model_column())
        from preferences import tooltip
        tooltip(self.tree,self._model_under_pointer)
        self._update_columns()

        ttk.Label(self, textvariable=self.detail, wraplength=750).pack(anchor="w")
        graph = ttk.Frame(self)
        graph.pack(fill="x", pady=(4, 6))
        self.percentile = ttk.Progressbar(graph, mode="determinate", length=145, maximum=100)
        self.percentile.pack(side="left")
        ttk.Label(graph, textvariable=self.percentile_label).pack(side="left", padx=8)
        self.open_leaderboard = ttk.Button(graph, text="Open leaderboard", command=self._open_source, state="disabled")
        self.open_leaderboard.pack(side="right")
        self.find_model = ttk.Button(graph,text="Find on Hugging Face",command=self._find_model,state="disabled")
        self.find_model.pack(side="right",padx=(0,6))
        self.lookup.trace_add("write", self._lookup_changed)

    def _lookup_changed(self, *_):
        self._render()
        self._save_layout()

    def set_library(self, models):
        self.library = models
        self._render()

    def set_model(self, model_id, base_model=None):
        model_id = model_id or ""
        if (model_id, base_model) == (self.model_id, self.base_model):
            return
        self.model_id = model_id
        self.base_model = base_model
        selected = self.tree.selection()
        if selected:
            self.tree.selection_remove(*selected)
        if self.model_id:
            self._load()
        else:
            self._render()

    def _update_columns(self):
        self.tree.configure(displaycolumns=tuple(key for key in self.column_order
                            if key == "model" or self.visible_columns[key].get()))
        self._fit_model_column()

    def _apply_visibility(self):
        self._update_columns()
        self._save_layout()

    def _change_view(self, _event):
        self._save_layout()
        self._load()

    def _fit_model_column(self):
        if not self.fit_defaults or self.tree.winfo_width()<=1:
            return
        others=sum(self.tree.column(key,"width") for key in self.tree["displaycolumns"] if key!="model")
        width=max(36,self.tree.winfo_width()-4-others)
        if width!=self.tree.column("model","width"):
            self.tree.column("model",width=width)

    def _horizontal_range(self, first, last):
        self.x_scroll.set(first,last)
        if float(first)==0 and float(last)>=1:
            self.x_scroll.grid_remove()
        elif not self.x_scroll.winfo_manager():
            self.x_scroll.grid(row=1,column=0,sticky="ew")

    def _model_under_pointer(self):
        x=self.tree.winfo_pointerx()-self.tree.winfo_rootx()
        y=self.tree.winfo_pointery()-self.tree.winfo_rooty()
        row=self.tree.identify_row(y)
        column=self.tree.identify_column(x)
        if row and column and self.tree.identify_region(x,y)=="cell" and self.tree.column(column,"id")=="model":
            return self.tree.set(row,"model")
        return ""

    def _reset_view(self):
        self.sort_column = None
        self.sort_descending = False
        self.column_order = list(_COLUMN_LABELS)
        self.fit_defaults = True
        for visible in self.visible_columns.values():
            visible.set(True)
        for key, _, width in RANKING_COLUMNS:
            self.tree.column(key,width=width)
        self._update_columns()
        self.tree.selection_remove(*self.tree.selection())
        self._load()
        self.tree.xview_moveto(0)
        self.tree.yview_moveto(0)
        self._save_layout()

    def _restore_layout(self):
        try:
            saved = json.loads(self.layout_path.read_text(encoding="utf-8"))
            order = saved.get("order", [])
            widths = saved.get("widths", {})
            hidden = saved.get("hidden", [])
            if saved.get("scope") in _SCOPES:self.scope.set(saved["scope"])
            if saved.get("board") in _BOARDS:self.board.set(saved["board"])
            if isinstance(saved.get("lookup"),str):self.lookup.set(saved["lookup"])
            if isinstance(hidden,list):
                self.hidden_columns = {key for key in hidden if isinstance(key,str) and key in _COLUMN_LABELS}
            previous_order=["model","source","parameters","ugi","writing","nat_int","willingness",
                            "political_lean","slop","elo","model_type","release_date"]
            previous_widths=dict(zip(previous_order,(218,102,56,52,59,69,43,64,48,50,65,89)))
            self.fit_defaults=saved.get("fit_defaults") is True or (order==previous_order and widths==previous_widths)
            if isinstance(order,list) and not (self.fit_defaults and order==previous_order):
                known = [key for key in order if isinstance(key,str) and key in _COLUMN_LABELS]
                if "repetition" not in known and "slop" in known:
                    known.insert(known.index("slop")+1,"repetition")
                self.column_order = list(dict.fromkeys(known + self.column_order))
            if isinstance(widths,dict) and not self.fit_defaults:
                self.column_widths = {key: width for key,width in widths.items()
                                      if key in _COLUMN_LABELS and type(width) is int and 36 <= width <= 3000}
        except (OSError, ValueError, AttributeError):
            pass

    def _save_layout(self):
        widths = {key: self.tree.column(key,"width") for key in _COLUMN_LABELS}
        try:
            self.layout_path.parent.mkdir(parents=True,exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=self.layout_path.parent,
                                             delete=False) as stream:
                path=Path(stream.name)
                hidden = [key for key, visible in self.visible_columns.items() if not visible.get()]
                json.dump({"order":self.column_order,"widths":widths,"fit_defaults":self.fit_defaults,
                           "hidden":hidden,"scope":self.scope.get(),"board":self.board.get(),
                           "lookup":self.lookup.get()},stream)
            try:
                path.replace(self.layout_path)
            finally:
                path.unlink(missing_ok=True)
        except OSError:
            self.status.set("Column layout could not be saved.")

    def _header_press(self,event):
        region=self.tree.identify_region(event.x,event.y)
        self.resizing=region=="separator"
        column=self.tree.identify_column(event.x)
        if region=="heading" and column:
            self.header_drag=(self.tree.column(column,"id"),event.x)
            return "break"

    def _header_move(self,event):
        if self.header_drag:
            if abs(event.x-self.header_drag[1])>=6:self.tree.configure(cursor="fleur")
            return "break"

    def _header_release(self,event):
        if self.resizing:
            self.resizing=False
            self.fit_defaults=False
            self.after_idle(self._save_layout)
        if self.header_drag:
            source,start=self.header_drag
            self.header_drag=None
            self.tree.configure(cursor="")
            if abs(event.x-start)<6:
                self._sort(source)
            else:
                target=self.tree.identify_column(event.x)
                if target and self.tree.identify_region(event.x,event.y) in ("heading","separator"):
                    target=self.tree.column(target,"id")
                    if target!=source:
                        index=self.column_order.index(target)
                        self.column_order.remove(source)
                        self.column_order.insert(index,source)
                        self._update_columns()
                        self._save_layout()
            return "break"

    def _sort(self, column):
        if self.sort_column == column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_column = column
            self.sort_descending = (column in _NUMERIC_COLUMNS and column not in {"slop","repetition"}) or column == "release_date"
        self._render()

    def _load(self):
        for source in SOURCES:
            result = self.results.get(source.key)
            expired = result and result.runs and time.time() - result.fetched_at >= CACHE_SECONDS and not result.error
            if source.key in self.pending or (result and not expired and not result.error):
                continue
            self.pending.add(source.key)
            threading.Thread(target=self._fetch, args=(source,), daemon=True).start()
        self._render()
        if self.pending and self.poll_id is None:
            self.poll_id = self.after(100, self._poll)

    def _fetch(self, source):
        self.inbox.put((source.key, fetch_source(source, self.cache_dir)))

    def _poll(self):
        self.poll_id = None
        changed = False
        while True:
            try:
                key, result = self.inbox.get_nowait()
            except queue.Empty:
                break
            self.results[key] = result
            self.pending.discard(key)
            changed = True
        if changed:
            self._render()
            if self.on_results_changed:self.on_results_changed()
        if self.pending:
            self.poll_id = self.after(100, self._poll)

    def _parent_runs(self,source):
        result=self.results.get(source.key)
        return [run for run in result.runs
                if not re.search(r"(?:^|[-_. /])exl[23](?:$|[-_. /])|\d(?:\.\d+)?\s*bpw\b",
                                 run.identity,re.I)] if result else []

    def matching_boards(self,identity,base=None):
        return [source.name for source in SOURCES
                if match_runs(self._parent_runs(source),base or identity)]

    def _candidates(self, scope):
        for source in SOURCES:
            if self.board.get() not in ("All leaderboards", source.name):
                continue
            runs = self._parent_runs(source)
            if scope == "Online rankings":
                for run in sorted(runs, key=lambda run: -run.score):
                    yield source, run, run.name, ""
                continue
            if scope == "Local library":
                models = self.library.items()
            else:
                models = [(self.model_id, (self.model_id, self.base_model))] if self.model_id else []
            seen = set()
            for _, (identity, base) in models:
                matched = match_runs(runs, base or identity)
                for run, method in matched:
                    if run in seen:continue
                    seen.add(run)
                    yield source, run, run.name, "Upstream reference" if base else method

    def _render(self):
        selected = self.tree.selection()
        previous = self.rows.get(selected[0]) if selected else None
        position = self.tree.yview()[0]
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        scope = self.scope.get()
        terms = self.lookup.get().casefold().split()
        publishers = {source.key: _PublishedNames(self.results.get(source.key, Snapshot([])).runs)
                      for source in SOURCES}
        candidates = []
        next_item = dict.fromkeys(publishers, 0)
        for source, run, model, method in self._candidates(scope):
            if not all(term in f"{model} {run.name}".casefold() for term in terms):
                continue
            item = f"{source.key}-{next_item[source.key]}"
            next_item[source.key] += 1
            values, evidence = _ranking_values(source, run, model, method, publishers)
            if method:
                evidence = "   ·   ".join(part for part in (method, evidence) if part)
            candidates.append((item, source, run, values, evidence))

        if self.sort_column:
            column = self.sort_column
            available = [row for row in candidates if row[3].get(column) not in (None, "")]
            missing = [row for row in candidates if row[3].get(column) in (None, "")]

            def sort_value(row):
                value = row[3][column]
                return value.casefold() if isinstance(value, str) else value

            available.sort(key=sort_value, reverse=self.sort_descending)
            candidates = available + missing
        for key, title in _COLUMN_LABELS.items():
            arrow = (" ▼" if self.sort_descending else " ▲") if self.sort_column == key else ""
            self.tree.heading(key, text=_SHORT_HEADERS.get(key,title) + arrow)
        for item, source, run, values, evidence in candidates:
            self.tree.insert("", "end", iid=item,
                             values=tuple(_display_cell(key, values.get(key)) for key in _COLUMN_LABELS))
            self.rows[item] = (source, run, evidence)
        if self.pending:
            self.status.set("Loading public leaderboards…")
        elif candidates:
            summary = [f"{len(candidates):,} results"]
            if scope == "Online rankings":
                summary.append("Elo is specific to each leaderboard")
            failures = [source.name for source in SOURCES if self.board.get() in ("All leaderboards", source.name)
                        and (result := self.results.get(source.key)) and not result.runs and result.error]
            if failures:
                summary.append("Unavailable · " + ", ".join(failures))
            self.status.set("   ·   ".join(summary))
        else:
            self.status.set(("No models match the lookup." if terms else
                             "No published parent-model results for this view.") if self.results else "")
        if self.rows:
            item = next((key for key,(source,run,_) in self.rows.items()
                         if previous and source.key==previous[0].key
                         and (run.identity,run.name)==(previous[1].identity,previous[1].name)),None)
            if item:
                self.tree.yview_moveto(position)
            else:
                item=next(iter(self.rows))
            self.tree.selection_set(item)
        self._row_selected()

    def _row_selected(self, _event=None):
        selection = self.tree.selection()
        source, run, evidence = self.rows.get(selection[0], (None, None, "")) if selection else (None, None, "")
        self.open_leaderboard.configure(state="normal" if source else "disabled")
        self.find_model.configure(state="normal" if run and self.on_find_model else "disabled")
        self.percentile["value"] = 0
        self.percentile_label.set("")
        self.detail.set("")
        result = self.results.get(source.key) if source else None
        if not result:
            return
        if not result.runs:
            self.detail.set(result.error)
            return
        stamp = datetime.fromtimestamp(result.fetched_at).strftime("%Y-%m-%d %H:%M")
        freshness = f"Retrieved {stamp}" if not result.error else f"Cached {stamp} · refresh failed"
        self.detail.set("   ·   ".join(part for part in (run.detail if run else "", evidence, freshness) if part))
        if run and len(result.runs) > 1:
            scores = sorted(row.score for row in result.runs)
            lower = bisect_left(scores, run.score)
            equal = bisect_right(scores, run.score) - lower
            percentile = 100 * (lower + (equal - 1) / 2) / (len(scores) - 1)
            self.percentile["value"] = percentile
            self.percentile_label.set(f"Score percentile {percentile:.0f} / 100 among {len(scores):,} published runs")

    def _open_source(self):
        selection = self.tree.selection()
        if selection and selection[0] in self.rows:
            webbrowser.open(self.rows[selection[0]][0].page)

    def _find_model(self):
        selection=self.tree.selection()
        _,run,_=self.rows.get(selection[0],(None,None,"")) if selection else (None,None,"")
        if run and self.on_find_model:
            self.on_find_model(run.identity)

    def destroy(self):
        if self.poll_id is not None:
            self.after_cancel(self.poll_id)
        super().destroy()
