"""Native editors for TabbyAPI directory settings and model-load requests."""

import io
import json
import math
import os
import tempfile
import tkinter as tk
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, ttk

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError


def center_popup(popup, owner, size=None):
    popup.update_idletasks()
    width, height = size or (popup.winfo_reqwidth(), popup.winfo_reqheight())
    x = owner.winfo_x() + (owner.winfo_width() - width) // 2
    y = owner.winfo_y() + (owner.winfo_height() - height) // 2
    popup.geometry(f"{width}x{height}+{x}+{y}")
    popup.deiconify()


def open_native_picker(owner, picker, **options):
    owner.update_idletasks()
    owner.lift()
    owner.update()
    return picker(parent=owner, **options)


def popup_message(owner, title, message, *, choices=("OK",), input_text=False):
    previous_grab = owner.grab_current()
    previous_focus = owner.focus_get()
    dialog = tk.Toplevel(owner)
    dialog.withdraw()
    dialog.title(title)
    dialog.transient(owner)
    dialog.resizable(False, False)
    frame = ttk.Frame(dialog, padding=16)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text=message, wraplength=520, justify="left").pack(anchor="w")
    if input_text:
        entry = ttk.Entry(frame, width=36)
        entry.pack(fill="x", pady=(8, 0))
    actions = ttk.Frame(frame)
    actions.pack(anchor="e", pady=(16, 0))
    result = None if input_text else False

    def accept():
        nonlocal result
        result = entry.get() if input_text else True
        dialog.destroy()

    confirm = ttk.Button(actions, text=choices[0], command=accept)
    confirm.pack(side="left")
    if len(choices) == 2:
        cancel = ttk.Button(actions, text=choices[1], command=dialog.destroy)
        cancel.pack(side="left", padx=(8, 0))
        cancel.bind("<Return>", lambda _: dialog.destroy())
    dialog.bind("<Escape>", lambda _: dialog.destroy())
    confirm.bind("<Return>", lambda _: accept())
    if input_text:
        entry.bind("<Return>", lambda _: accept())
    center_popup(dialog, owner)
    dialog.wait_visibility()
    dialog.grab_set()
    (entry if input_text else confirm).focus_set()
    owner.wait_window(dialog)
    if previous_grab and previous_grab.winfo_exists():
        previous_grab.grab_set()
    if previous_focus and previous_focus.winfo_exists():
        previous_focus.focus_set()
    return result


DIRECTORIES = (
    ("model", "model_dir", "Model directory", "models"),
    ("draft_model", "draft_model_dir", "Draft model directory", "models"),
    ("embeddings", "embedding_model_dir", "Embedding model directory", "models"),
    ("lora", "lora_dir", "LoRA directory", "loras"),
)
STARTUP_MODELS = (
    ("model", "model_name", "Startup model", "model_dir"),
    ("draft_model", "draft_model_name", "Startup draft model", "draft_model_dir"),
    ("embeddings", "embedding_model_name", "Startup embedding model", "embedding_model_dir"),
)


def yaml_editor():
    editor = YAML()
    editor.preserve_quotes = True
    return editor


def load_config(snapshot):
    data = yaml_editor().load(snapshot.decode("utf-8-sig"))
    if not isinstance(data, Mapping):
        raise ValueError("TabbyAPI's config.yml must contain a mapping.")
    for section, *_ in DIRECTORIES:
        if section in data and not isinstance(data[section], Mapping):
            raise ValueError(f"TabbyAPI's {section!r} configuration must contain a mapping.")
    return data


def read_preferences(install_dir):
    """Return the settings shown by the GUI, preserving relative path spelling."""
    data = load_config((Path(install_dir) / "config.yml").read_bytes())
    return config_values(data)


def config_values(data):
    values = {}
    for section, key, _, default in DIRECTORIES:
        values[key] = str(data.get(section, {}).get(key) or default)
    for section, key, _, _ in STARTUP_MODELS:
        values[key] = str(data.get(section, {}).get(key) or "")
    return values


def save_config(config_path, snapshot, values):
    """Update the requested keys, keeping a byte-for-byte backup of the prior file."""
    if config_path.read_bytes() != snapshot:
        raise ValueError("config.yml changed on disk. Reload settings before saving.")
    data = load_config(snapshot)
    original = config_values(data)
    changed = {key for key, value in values.items() if value != original[key]}
    if not changed:
        return None

    for section, key, label, _ in DIRECTORIES:
        if key in changed:
            directory = config_path.parent / values[key]
            if not values[key] or not directory.is_dir():
                raise ValueError(f"Choose an existing folder for {label.lower()}.")
            data.setdefault(section, {})[key] = values[key]

    for section, key, label, directory_key in STARTUP_MODELS:
        model = values[key]
        if (key in changed or directory_key in changed) and model:
            model_path = config_path.parent / values[directory_key] / model
            if not model_path.is_dir():
                raise ValueError(
                    f"{label} folder was not found at {model_path}. "
                    "Choose its directory, enter the correct model folder, or clear the startup model."
                )
        if key in changed:
            data.setdefault(section, {})[key] = model or None

    stream = io.StringIO()
    editor = yaml_editor()
    editor.line_break = "\r\n" if b"\r\n" in snapshot else "\n"
    editor.dump(data, stream)
    encoding = "utf-8-sig" if snapshot.startswith(b"\xef\xbb\xbf") else "utf-8"
    payload = stream.getvalue().encode(encoding)
    load_config(payload)

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup = config_path.with_name(f"{config_path.name}.tabbygui-{timestamp}.bak")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=config_path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(payload)
            file.flush()
            os.fsync(file.fileno())
        if config_path.read_bytes() != snapshot:
            raise ValueError("config.yml changed on disk. Reload settings before saving.")
        with backup.open("xb") as file:
            file.write(snapshot)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(config_path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return backup


def tooltip(widget, text):
    pending = bubble = None
    current = None

    def hide(_event=None):
        nonlocal pending, bubble
        if pending is not None:
            widget.after_cancel(pending)
            pending = None
        if bubble:
            bubble.destroy()
            bubble = None

    def show():
        nonlocal pending, bubble
        pending = None
        message = text() if callable(text) else text
        if not hovering() or not message:
            hide()
            return
        bubble = tk.Toplevel(widget)
        bubble.overrideredirect(True)
        ttk.Label(bubble,text=message,padding=8,wraplength=380,relief="solid").pack()
        bubble.update_idletasks()
        x,y=widget.winfo_pointerx(),widget.winfo_pointery()
        width,height=bubble.winfo_reqwidth(),bubble.winfo_reqheight()
        if x+14+width>widget.winfo_screenwidth():x-=width+28
        if y+18+height>widget.winfo_screenheight():y-=height+36
        bubble.geometry(f"+{max(0,x+14)}+{max(0,y+18)}")
        pending = widget.after(100, watch)

    def hovering():
        if not widget.winfo_viewable():
            return False
        pointed = widget.winfo_containing(widget.winfo_pointerx(), widget.winfo_pointery())
        return pointed == widget

    def watch():
        nonlocal pending
        pending = None
        if hovering() and (not callable(text) or text()==current):
            pending = widget.after(100, watch)
        else:
            hide()

    def enter(_event):
        nonlocal pending,current
        hide()
        current=text() if callable(text) else text
        if current:pending = widget.after(500,show)

    def motion(event):
        if text()!=current:enter(event)

    for event,action in (("<Enter>",enter),("<Leave>",hide),("<ButtonPress>",hide),("<Unmap>",hide),("<Destroy>",hide)):
        widget.bind(event,action,add="+")
    if callable(text):widget.bind("<Motion>",motion,add="+")


def startup_checkpoints(root):
    found = []

    def scan(folder, depth):
        try:
            children = sorted(folder.iterdir())
        except OSError:
            return
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue
            try:
                cfg=json.loads((child/"config.json").read_text(encoding="utf-8-sig"))
            except (OSError,ValueError):
                cfg={}
            if isinstance(cfg,Mapping) and cfg.get("architectures"):
                found.append(child.relative_to(root).as_posix())
            elif depth < 4:
                scan(child,depth+1)

    scan(root,1)
    return sorted(found,key=str.casefold)


class PreferencesFrame(ttk.Frame):
    """Edit the config file of the instance controlled by TabbyTray."""

    def __init__(self, parent, *, on_saved, install_dir):
        super().__init__(parent, padding=4)
        self.install_dir = Path(install_dir)
        self.config_path = self.install_dir / "config.yml"
        self.on_saved = on_saved
        self.snapshot = None
        self.values = {}
        self.startup_fields = {}
        self.status = tk.StringVar(master=self)

        ttk.Label(self, text="TabbyAPI configuration", font=("Segoe UI Semibold", 13)).pack(anchor="w")
        ttk.Label(self, text=str(self.config_path)).pack(anchor="w", pady=(2, 12))

        directories = ttk.LabelFrame(self, text="Directories", padding=10)
        directories.pack(fill="x")
        directories.columnconfigure(1, weight=1)
        for row, (_, key, label, _) in enumerate(DIRECTORIES):
            self.path_row(directories, row, key, label, browse=True)

        startup = ttk.LabelFrame(self, text="Startup models", padding=10)
        startup.pack(fill="x", pady=(12, 0))
        startup.columnconfigure(1, weight=1)
        for row, (_, key, label, directory_key) in enumerate(STARTUP_MODELS):
            variable=tk.StringVar(master=self)
            self.values[key]=variable
            ttk.Label(startup,text=label).grid(row=row,column=0,sticky="w",padx=(0,10),pady=3)
            combo=ttk.Combobox(startup,textvariable=variable,state="readonly",
                              postcommand=lambda k=key,d=directory_key:self.refresh_models(k,d))
            combo.grid(row=row,column=1,sticky="ew",pady=3)
            self.startup_fields[key]=combo
            tooltip(combo,"Choose a checkpoint from its configured folder, or choose None to skip startup loading.")
        ttk.Label(startup, text="Choose None to skip loading that model at startup.").grid(
            row=len(STARTUP_MODELS), column=0, columnspan=2, sticky="w", pady=(5, 0)
        )

        actions = ttk.Frame(self)
        actions.pack(fill="x", pady=(12, 0))
        self.save_button = ttk.Button(actions, text="Save settings", command=self.save)
        self.save_button.pack(side="left")
        ttk.Button(actions, text="Reload from disk", command=self.reload).pack(side="left", padx=6)
        ttk.Label(
            self,
            text="Changes take effect the next time TabbyTray starts TabbyAPI.",
            wraplength=620,
        ).pack(anchor="w", pady=(10, 0))
        ttk.Label(self, textvariable=self.status, wraplength=720).pack(anchor="w", pady=(4, 0))
        self.reload()

    def draft(self):
        if self.snapshot is None:
            return {}
        original = config_values(load_config(self.snapshot))
        return {key: variable.get() for key, variable in self.values.items()
                if variable.get() != (original[key] or ("(None)" if key in self.startup_fields else ""))}

    def restore_draft(self, draft):
        for key, value in draft.items():
            if key in self.values and isinstance(value, str):
                self.values[key].set(value)
        if draft:
            self.status.set("Unsaved edits restored. Save settings to apply them on the next server start.")

    def path_row(self, parent, row, key, label, browse=False):
        variable = tk.StringVar(master=self)
        self.values[key] = variable
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)
        entry=ttk.Entry(parent,textvariable=variable)
        entry.grid(row=row,column=1,sticky="ew",pady=3)
        tooltip(entry,f"TabbyAPI {label.lower()}. Relative paths start in the TabbyAPI installation folder.")
        if browse:
            ttk.Button(parent, text="Browse…", command=lambda: self.browse(variable)).grid(
                row=row, column=2, padx=(6, 0), pady=3
            )

    def browse(self, variable):
        initial = self.install_dir / variable.get()
        folder = open_native_picker(
            self.winfo_toplevel(), filedialog.askdirectory,
            initialdir=initial if initial.is_dir() else self.install_dir,
            mustexist=True,
        )
        if folder:
            variable.set(str(Path(folder)))

    def reload(self):
        try:
            snapshot = self.config_path.read_bytes()
            values = config_values(load_config(snapshot))
        except (OSError, ValueError, YAMLError) as error:
            self.snapshot = None
            self.save_button.state(["disabled"])
            self.status.set(str(error))
            return
        self.snapshot = snapshot
        for key, value in values.items():
            self.values[key].set(value or ("(None)" if key in self.startup_fields else ""))
        for _,key,_,directory_key in STARTUP_MODELS:
            self.refresh_models(key,directory_key)
        self.save_button.state(["!disabled"])
        self.status.set("")

    def save(self):
        if self.snapshot is None:
            return
        values = {key: variable.get().strip() for key, variable in self.values.items()}
        for key in self.startup_fields:
            if values[key]=="(None)":values[key]=""
        try:
            backup = save_config(self.config_path, self.snapshot, values)
        except (OSError, ValueError, YAMLError) as error:
            popup_message(self.winfo_toplevel(), "TabbyAPI settings", str(error))
            return
        if backup is None:
            self.status.set("Settings already match config.yml.")
            return
        self.reload()
        self.status.set(f"Saved. Backup created at {backup}")
        self.on_saved({
            key: (self.install_dir / values[key]).resolve()
            for _, key, _, _ in DIRECTORIES
        })

    def refresh_models(self,key,directory_key):
        choices=startup_checkpoints(self.install_dir/self.values[directory_key].get())
        current=self.values[key].get()
        if current not in ("","(None)") and current not in choices:
            choices.append(current)
        self.startup_fields[key]["values"]=("(None)",*choices)


# These fields are present in the installed API. A live schema can narrow the
# list and supply current type constraints and additional draft/load options.
LOAD_GROUPS = {
    "Context and cache": {
        "backend": ("Backend", "string"),
        "max_seq_len": ("Context tokens", "integer"),
        "cache_size": ("Cache tokens", "integer"),
        "cache_mode": ("Cache mode", "string"),
        "recurrent_state_fp32": ("FP32 recurrent state", "boolean"),
        "chunk_size": ("Chunk tokens", "integer"),
        "output_chunking": ("Output chunking", "boolean"),
        "max_batch_size": ("Maximum batch size", "integer"),
        "rope_scale": ("RoPE scale", "number"),
        "rope_alpha": ("RoPE alpha", "mixed"),
        "recurrent_checkpoint_interval": ("Generation checkpoint tokens", "integer"),
        "recurrent_checkpoint_interval_pp": ("Prompt checkpoint tokens", "integer"),
    },
    "GPU and offload": {
        "gpu_split_auto": ("Automatic GPU split", "boolean"),
        "gpu_split": ("GPU split (GiB per GPU)", "array"),
        "autosplit_reserve": ("Auto split reserve (MiB per GPU)", "array"),
        "tensor_parallel": ("Tensor parallelism", "boolean"),
        "tensor_parallel_backend": ("Tensor parallel backend", "string"),
        "layer_map": ("GPU layer map", "mixed"),
        "cpu_moe_offload_layers": ("MoE layers on CPU", "integer"),
        "cpu_moe_split_experts": ("MoE experts on CPU per layer", "integer"),
        "cpu_moe_threads": ("CPU MoE threads", "integer"),
        "cpu_moe_pinned_arena": ("Pin CPU MoE buffers", "boolean"),
        "embed_stream_from_disk": ("Stream embeddings from disk", "boolean"),
        "ngram_ram": ("Keep n-gram cache in RAM", "boolean"),
    },
    "Vision and output": {
        "vision": ("Enable image input", "boolean"),
        "vision_offload": ("Keep vision weights in RAM", "boolean"),
        "warmup": ("Warm up on load", "boolean"),
        "prompt_template": ("Prompt template", "string"),
        "sampling": ("Sampling settings", "object"),
        "tool_format": ("Tool call format", "string"),
        "harmony": ("Harmony format", "boolean"),
        "muse_glimmer": ("Muse Glimmer", "boolean"),
    },
    "Thinking": {
        "template_vars_default": ("Default template variables", "object"),
        "template_vars_force": ("Forced template variables", "object"),
        "force_enable_thinking": ("Legacy force thinking", "boolean"),
        "reasoning": ("Parse reasoning output", "boolean"),
        "reasoning_start_token": ("Reasoning start token", "string"),
        "reasoning_end_token": ("Reasoning end token", "string"),
        "start_in_reasoning": ("Initial reasoning parser state", "string"),
        "tool_calls_in_reasoning": ("Tool calls in reasoning", "boolean"),
        "reasoning_budget_tokens": ("Reasoning budget tokens", "integer"),
        "reasoning_budget_message": ("Reasoning budget message", "string"),
    },
}
DRAFT_FIELDS = {
    "draft_mode": ("Draft mode", "string"),
    "draft_model_name": ("Draft model name", "string"),
    "draft_cache_mode": ("Draft cache mode", "string"),
    "draft_num_tokens": ("Draft tokens", "integer"),
    "dynamic_draft": ("Dynamic drafting", "boolean"),
    "draft_confidence": ("Draft confidence", "number"),
    "ngram_match_min": ("Minimum n-gram match", "integer"),
    "hybrid_draft_tokens": ("Hybrid draft tokens", "integer"),
    "draft_rope_scale": ("Draft RoPE scale", "number"),
    "draft_rope_alpha": ("Draft RoPE alpha", "mixed"),
    "draft_gpu_split": ("Draft GPU split (GiB per GPU)", "array"),
}
BOOLEAN_CHOICES = ("", "true", "false")
FIELD_CHOICES = {
    "draft_mode": ("", "model", "disabled", "mtp", "ngram"),
    "start_in_reasoning": ("", "auto", "always", "never"),
}
THINKING_CHOICES = ("Inherit", "Force on", "Force off")
FIELD_HELP = {
    "gpu_split_auto": "Place layers automatically. An explicit GPU split or layer map takes precedence.",
    "gpu_split": "Enter the VRAM budget for each GPU in GiB, in device order.",
    "autosplit_reserve": "VRAM to leave free per GPU during automatic placement, in MiB.",
    "tensor_parallel": "Distribute computation across GPUs. CPU MoE expert splitting requires this to be off.",
    "cpu_moe_offload_layers": "Move entire mixture-of-experts layers to CPU inference.",
    "cpu_moe_split_experts": "Move the given number of routed experts per layer to CPU inference.",
    "vision": "Enable image input for a checkpoint with a vision encoder.",
    "vision_offload": "Keep compatible vision weights in system RAM when image input is enabled.",
    "reasoning": "Separate detected reasoning from the answer in the API response.",
    "start_in_reasoning": "Choose how the parser classifies the first generated tokens. Auto inspects the rendered prompt.",
    "template_vars_default": "Chat template defaults that clients can override per request.",
    "template_vars_force": "Chat template variables that take precedence over values supplied by clients.",
    "force_enable_thinking": "Deprecated. Use the Template thinking control with a compatible chat template.",
    "reasoning_budget_tokens": "Set the default reasoning token limit. Zero ends reasoning as soon as it starts.",
}
REQUEST_ONLY = {"model_name", "skip_queue", "draft_model"}


def schema_type(spec, default):
    choices = [item for item in spec.get("anyOf", [spec]) if item.get("type") != "null"]
    if len(choices) == 1:
        choice = choices[0]
        return choice.get("type", default), choice
    return "mixed", spec


def field_text(value, kind):
    if value is None:
        return ""
    if kind == "string" and isinstance(value, str):
        return '""' if not value else value
    return json.dumps(value, ensure_ascii=False)


def read_field(text, kind, spec, label):
    if kind == "string":
        return "" if text == '""' else text
    if kind == "mixed" and not text.startswith(("[", "{", '"')):
        try:
            value = json.loads(text)
        except ValueError:
            return text
    else:
        if kind == "array" and not text.startswith("["):
            text = f"[{text}]"
        try:
            value = json.loads(text)
        except ValueError as error:
            raise ValueError(f"{label} needs a valid {kind} value.") from error

    if kind == "array":
        if not isinstance(value, list):
            raise ValueError(f"{label} needs a list.")
        item_type = spec.get("items", {}).get("type")
        if item_type in ("integer", "number") or not item_type:
            for item in value:
                check_number(item, item_type or "number", {}, label)
    elif kind in ("integer", "number"):
        check_number(value, kind, spec, label)
    elif kind == "object" and not isinstance(value, dict):
        raise ValueError(f"{label} needs a JSON object.")
    elif kind == "boolean" and not isinstance(value, bool):
        raise ValueError(f"{label} needs true or false.")
    return value


def check_number(value, kind, spec, label):
    classes = (int,) if kind == "integer" else (int, float)
    if type(value) not in classes or isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{label} needs a finite {kind} value.")
    if "exclusiveMinimum" in spec and value <= spec["exclusiveMinimum"]:
        raise ValueError(f"{label} must be greater than {spec['exclusiveMinimum']}.")
    if "exclusiveMaximum" in spec and value >= spec["exclusiveMaximum"]:
        raise ValueError(f"{label} must be less than {spec['exclusiveMaximum']}.")
    if "multipleOf" in spec and value % spec["multipleOf"]:
        raise ValueError(f"{label} must be a multiple of {spec['multipleOf']}.")


class AdvancedLoadDialog(tk.Toplevel):
    """Apply structured edits to a copy of the main YAML editor's request."""

    def __init__(self, parent, values, on_apply, properties=None, draft_properties=None, *, capability_note=""):
        super().__init__(parent)
        self.withdraw()
        self.title("Advanced model load options")
        self.transient(parent.winfo_toplevel())
        self.minsize(610, 410)
        self.values = values
        self.on_apply = on_apply
        self.fields = {}
        self.thinking = None

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text='Blank fields inherit the model or server defaults. Use "" to set an empty string.',
            wraplength=640,
        ).pack(anchor="w", pady=(0, 8))
        if capability_note:
            ttk.Label(body, text=capability_note, wraplength=640).pack(anchor="w", pady=(0, 8))
        book = ttk.Notebook(body)
        book.pack(fill="both", expand=True)

        remaining = dict(properties or {})
        for title, fields in LOAD_GROUPS.items():
            options = fields if properties is None else {key: field for key, field in fields.items() if key in properties}
            for key in options:
                remaining.pop(key, None)
            if options:
                self.add_page(book, title, options, values, properties or {})

        draft = values.get("draft_model") or {}
        if (properties is None or "draft_model" in properties) and isinstance(draft, Mapping):
            options = DRAFT_FIELDS
            if draft_properties is not None:
                options = {
                    key: DRAFT_FIELDS.get(key, (key.replace("_", " ").capitalize(), "mixed"))
                    for key in draft_properties
                }
            self.add_page(book, "Draft model", options, draft, draft_properties or {}, draft=True)

        additional = {
            key: (key.replace("_", " ").capitalize(), "mixed")
            for key in remaining.keys() - REQUEST_ONLY
        }
        if additional:
            self.add_page(book, "Other options", dict(sorted(additional.items())), values, remaining)

        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="Apply to load options", command=self.apply).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right", padx=6)
        self.bind("<Escape>", lambda _: self.destroy())
        center_popup(self, parent.winfo_toplevel(), (690, 570))
        self.grab_set()

    def add_page(self, book, title, options, values, properties, draft=False):
        page = ttk.Frame(book, padding=(0, 2))
        book.add(page, text=title)
        description = tk.StringVar(master=self)
        ttk.Label(page, textvariable=description, wraplength=575, padding=(10, 5)).pack(
            side="bottom", anchor="w"
        )
        color = ttk.Style(self).lookup("TFrame", "background")
        canvas = tk.Canvas(page, background=color, highlightthickness=0)
        scrollbar = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        form = ttk.Frame(canvas, padding=10)
        window = canvas.create_window(0, 0, anchor="nw", window=form)
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        form.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        form.columnconfigure(1, weight=1)

        def scroll(event):
            canvas.yview_scroll(-int(event.delta / 120), "units")
            return "break"

        def reveal(event, hint):
            description.set(hint)
            field = event.widget
            total = form.winfo_height()
            visible_top = canvas.canvasy(0)
            visible_bottom = visible_top + canvas.winfo_height()
            field_top = field.winfo_y()
            field_bottom = field_top + field.winfo_height()
            if field_top < visible_top:
                canvas.yview_moveto(field_top / total)
            elif field_bottom > visible_bottom:
                canvas.yview_moveto((field_bottom - canvas.winfo_height()) / total)

        canvas.bind("<MouseWheel>", scroll)
        form.bind("<MouseWheel>", scroll)
        first_row = 1
        if title == "Thinking":
            self.add_thinking_controls(form, options, values)
            first_row = 3
        for row, (key, (label, fallback)) in enumerate(options.items(), first_row):
            kind, spec = schema_type(properties.get(key, {}), fallback)
            initial = field_text(values.get(key), kind)
            variable = tk.StringVar(master=self, value=initial)
            field_label = ttk.Label(form, text=label)
            field_label.grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)
            field_label.bind("<MouseWheel>", scroll)
            choices = FIELD_CHOICES.get(key)
            if kind == "boolean":
                choices = BOOLEAN_CHOICES
            elif "enum" in spec:
                choices = ("", *spec["enum"])
            if choices:
                field = ttk.Combobox(form, textvariable=variable, values=choices, state="readonly")
            else:
                field = ttk.Entry(form, textvariable=variable)
            field.grid(row=row, column=1, sticky="ew", pady=3)
            hint = FIELD_HELP.get(key) or properties.get(key, {}).get("description", "")
            if not hint and kind == "array":
                hint = "Enter comma-separated values or a JSON array."
            if not hint and kind == "object":
                hint = "Enter a JSON object."
            field.bind("<FocusIn>", lambda event, hint=hint: reveal(event, hint))
            tooltip(field,hint or f"TabbyAPI option: {key}. Blank inherits the preset or server default.")
            if isinstance(field, ttk.Entry) and not isinstance(field, ttk.Combobox):
                field.bind("<MouseWheel>", scroll)
            self.fields[(draft, key)] = (variable, initial, kind, spec, label)

    def add_thinking_controls(self, form, options, values):
        if "template_vars_force" in options:
            forced = values.get("template_vars_force")
            enable = forced.get("enable_thinking") if isinstance(forced, Mapping) else None
            initial = "Force on" if enable is True else "Force off" if enable is False else "Inherit"
            variable = tk.StringVar(master=self, value=initial)
            ttk.Label(form, text="Template thinking").grid(row=1, column=0, sticky="w", pady=3)
            ttk.Combobox(form, textvariable=variable, values=THINKING_CHOICES, state="readonly").grid(
                row=1, column=1, sticky="ew", pady=3
            )
            self.thinking = (variable, initial)
        ttk.Label(
            form,
            text="Template thinking applies when the chat template reads enable_thinking. "
                 "To seed a thought, send a response prefix in the chat request.",
            wraplength=575,
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(3, 8))

    def apply(self):
        result = dict(self.values)
        draft = dict(result.get("draft_model") or {}) if isinstance(result.get("draft_model"), Mapping) else {}
        draft_changed = False
        try:
            for (is_draft, key), (variable, initial, kind, spec, label) in self.fields.items():
                text = variable.get().strip()
                if text == initial:
                    continue
                target = draft if is_draft else result
                if text:
                    target[key] = read_field(text, kind, spec, label)
                else:
                    target.pop(key, None)
                draft_changed |= is_draft
            if draft_changed:
                if draft:
                    result["draft_model"] = draft
                else:
                    result.pop("draft_model", None)
            if self.thinking is not None:
                variable, initial = self.thinking
                thinking = variable.get()
                if thinking != initial:
                    self.apply_thinking(result, thinking)
            if result.get("cpu_moe_offload_layers") and result.get("cpu_moe_split_experts"):
                raise ValueError("Choose either CPU MoE layers or CPU MoE experts per layer.")
            if result.get("tensor_parallel") and result.get("cpu_moe_split_experts"):
                raise ValueError("CPU MoE experts per layer require tensor parallelism to be disabled.")
            self.on_apply(result)
        except ValueError as error:
            popup_message(self, "Advanced model load options", str(error))
            return
        self.destroy()

    def apply_thinking(self, result, choice):
        forced = dict(result.get("template_vars_force") or {})
        if choice == "Inherit":
            forced.pop("enable_thinking", None)
        else:
            forced["enable_thinking"] = choice == "Force on"
        if forced:
            result["template_vars_force"] = forced
        else:
            result.pop("template_vars_force", None)
