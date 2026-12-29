import ctypes
import ipaddress
import json
import os
import platform
import queue
import re
import sys
import threading
import time
import tkinter as tk
import webbrowser
import winreg
from collections import deque
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.font import Font
from urllib.parse import urlsplit

# pythonw starts without console streams. Hugging Face's progress writer
# expects stderr to be writable; TabbyGUI shows file progress in its footer.
if sys.stdout is None:
    sys.stdout=open(os.devnull,"w",encoding="utf-8")
if sys.stderr is None:
    sys.stderr=open(os.devnull,"w",encoding="utf-8")

try:
    import engine as e
    import yaml
    from preferences import center_popup, open_native_picker, popup_message, tooltip
except Exception as error:
    if __name__ == "__main__":
        if isinstance(error, ImportError):
            detail = f"Check the TabbyAPI Python environment and dependencies.\n{error}"
        else:
            detail = "Check the selected TabbyAPI folder and config.yml."
        messagebox.showerror("TabbyGUI could not start", detail)
    raise

kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
kernel.CreateEventW.restype = ctypes.c_void_p
kernel.SetEvent.argtypes = [ctypes.c_void_p]
kernel.CloseHandle.argtypes = [ctypes.c_void_p]
kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]

def event(name):
    return kernel.CreateEventW(None, False, False, "Local\\TabbyGUI."+name)

def notify_tray(name):
    handle = event(name)
    exists = ctypes.get_last_error() == 183
    if exists:
        kernel.SetEvent(handle)
    kernel.CloseHandle(handle)
    if not exists:
        raise RuntimeError("Open the TabbyGUI tray launcher first.")

def text_value(widget, value):
    widget.delete("1.0","end")
    widget.insert("1.0",value)

CONSOLE_LINKS = re.compile(
    r"""https?://[^\s<>"']+|(?<![\w.:])(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?"""
    r"""(?![\w]|\.\d)|\[[0-9a-f:]+\](?::\d{1,5})?|(?<![\w:])[0-9a-f]*:[0-9a-f:]+(?![\w:])""",
    re.IGNORECASE,
)

def console_links(value):
    for match in CONSOLE_LINKS.finditer(value):
        label=match.group().rstrip(".,);}")
        try:
            parsed=urlsplit(label if "://" in label else "//"+label)
            if parsed.scheme:
                if not parsed.hostname or parsed.username is not None:
                    continue
                target=label.split("#key=",1)[0]
            else:
                host=label if label.count(":")>1 and not label.startswith("[") else parsed.hostname
                ipaddress.ip_address(host)
                target=None
        except ValueError:
            continue
        yield match.start(), match.start()+len(label), label, target

def buttons(parent, actions):
    row = ttk.Frame(parent)
    row.pack(fill="x",pady=5)
    for label, command in actions:
        style="Primary.TButton" if label=="Load model" else "TButton"
        ttk.Button(row,text=label,command=command,style=style).pack(side="left",padx=(0,6))
    return row

SAMPLERS = {
    "temperature": ("Temperature",10,"Controls randomness. Zero uses greedy sampling."),
    "top_p": ("Top P",1,"Limits sampling to tokens within this cumulative probability."),
    "min_p": ("Min P",1,"Drops tokens below this fraction of the most likely token’s probability."),
}

class Window:
    def __init__(self,root):
        self.root = root
        self.q = queue.Queue()
        self.busy = False
        self.gpus = []
        self.history = deque(maxlen=72)
        self.name = tk.StringVar()
        self.state = tk.StringVar(value="Connecting to TabbyAPI")
        self.status = tk.StringVar()
        self.footer_message = tk.StringVar(value="Connecting to TabbyAPI…")
        self.footer_mode = tk.StringVar(value="CONNECTING")
        self.status_until = 0
        self.server_action = None
        self.idle_file=Path(os.environ.get("LOCALAPPDATA",e.TRAY))/"TabbyGUI"/"desktop.json"
        desktop=e.read_json(self.idle_file)
        self.idle_minutes=desktop.get("idle_minutes",0)
        drafts=desktop.get("thinking_drafts")
        self.thinking_drafts=drafts if isinstance(drafts,dict) else {}
        drafts=desktop.get("sampling_drafts")
        self.sampling_drafts=drafts if isinstance(drafts,dict) else {}
        self.editor_model=""
        self.saved_sampling={}
        self.start_requested_until=0
        self.last_activity=time.monotonic()
        self.activity_marker=None
        self.hardware = tk.StringVar()
        self.gpu_text = tk.StringVar(value="Detecting GPU…")
        self.model_info = tk.StringVar()
        self.active = ""
        self.initial_model_selection = True
        self.schema = {}
        self.last_log = None
        self.saved_text = ""
        self.models = {}
        self.choices = []
        self.fields = {}
        self.capability_controls={}
        root.title("TabbyGUI")
        position=desktop.get("window_position")
        if isinstance(position,dict) and all(type(position.get(k)) is int for k in ("width","height","x","y")):
            width=max(1030,min(position["width"],root.winfo_screenwidth()))
            height=max(735,min(position["height"],root.winfo_screenheight()))
            x=max(0,min(position["x"],root.winfo_screenwidth()-width))
            y=max(0,min(position["y"],root.winfo_screenheight()-height))
            root.geometry(f"{width}x{height}+{x}+{y}")
        else:
            root.geometry("1200x875+70+50")
        root.minsize(1030,735)
        if (e.TRAY/"tabby.ico").is_file():
            root.iconbitmap(str(e.TRAY/"tabby.ico"))
        style = ttk.Style()
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                dark = not winreg.QueryValueEx(k,"AppsUseLightTheme")[0]
        except OSError:
            dark = False
        self.bg,self.fg,self.panel,self.accent = ("#1c2026","#f1f4f8","#292f38","#75c8ff") if dark else ("#f4f6f9","#172635","#ffffff","#006aa3")
        primary="#087cc2"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,r"Software\Microsoft\Windows\DWM") as key:
                argb=winreg.QueryValueEx(key,"ColorizationColor")[0]
            rgb=[(argb>>shift)&255 for shift in (16,8,0)]
            primary="#%02x%02x%02x"%tuple(int(v*.58) for v in rgb)
            self.accent=("#%02x%02x%02x"%tuple(int(v+(255-v)*.47) for v in rgb)) if dark else primary
        except OSError:
            pass
        style.theme_use("clam")
        edge="#454d59" if dark else "#c6cfd9"
        hover="#353e4b" if dark else "#e8eef5"
        pressed="#414d5c" if dark else "#dce6f1"
        selection="#315475" if dark else "#cce0f4"
        focus="#7399bc" if dark else "#577ea4"
        root.option_add("*Font",("Segoe UI",12))
        root.option_add("*TCombobox*Listbox.background",self.panel)
        root.option_add("*TCombobox*Listbox.foreground",self.fg)
        root.option_add("*TCombobox*Listbox.selectBackground",selection)
        root.option_add("*TCombobox*Listbox.selectForeground",self.fg)
        style.configure(".",background=self.bg,foreground=self.fg,fieldbackground=self.panel,font=("Segoe UI",12),
                        bordercolor=edge,lightcolor=edge,darkcolor=edge,troughcolor=self.panel)
        style.configure("TButton",padding=(10,5),background=self.panel,borderwidth=1,relief="flat")
        style.configure("Primary.TButton",background=primary,foreground="white",font=("Segoe UI Semibold",12))
        style.configure("Treeview",rowheight=30,background=self.panel,fieldbackground=self.panel,foreground=self.fg)
        style.map("Treeview",background=[("selected","#12669b")],foreground=[("selected","#ffffff")])
        style.configure("Hero.TFrame",background=self.panel)
        style.configure("Hero.TLabel",background=self.panel,foreground=self.accent,font=("Segoe UI Semibold",27))
        style.configure("Status.TLabel",background=self.panel,foreground=self.fg,font=("Segoe UI Semibold",12))
        style.configure("Activity.TLabel",background=self.panel,foreground=self.accent,font=("Segoe UI Semibold",11))
        style.map("Primary.TButton",background=[("pressed",pressed),("active",hover)],
                  foreground=[("pressed",self.fg),("active",self.fg)],bordercolor=[("focus",focus)])
        style.configure("Horizontal.TProgressbar",background=self.accent,troughcolor=self.panel,borderwidth=0,
                        lightcolor=self.accent,darkcolor=self.accent,thickness=7)
        style.configure("TNotebook",borderwidth=0,tabmargins=(0,3,0,4))
        style.configure("TEntry",padding=(5,3))
        style.configure("TCombobox",padding=(5,3),arrowcolor=self.fg)
        style.configure("Treeview.Heading",background=self.panel,foreground=self.fg)
        style.map("Treeview.Heading",background=[("active",edge)],foreground=[("active",self.fg)])
        style.configure("Vertical.TScrollbar",background=self.panel,arrowcolor=self.fg,troughcolor=self.bg)
        for widget in ("TButton","TMenubutton","TCheckbutton","TRadiobutton"):
            style.map(widget,background=[("pressed",pressed),("active",hover)],bordercolor=[("focus",focus)])
        style.configure("TNotebook.Tab",padding=(18,8))
        style.map("TNotebook.Tab",background=[("selected",self.panel)],foreground=[("selected",self.accent)])
        for widget in ("TEntry","TCombobox","TSpinbox"):
            style.configure(widget,selectbackground=selection,selectforeground=self.fg,insertcolor=self.fg)
            style.map(widget,fieldbackground=[("focus",self.panel),("readonly",self.panel),("active",self.panel)],
                      background=[("pressed",pressed),("active",hover)],bordercolor=[("focus",focus)],
                      selectbackground=[("focus",selection)],selectforeground=[("focus",self.fg)],
                      foreground=[("readonly",self.fg)])
        self.text_selection=selection
        root.configure(bg=self.bg)
        root.update_idletasks()
        hwnd=ctypes.windll.user32.GetParent(root.winfo_id())
        dark_title=ctypes.c_int(dark)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd,20,ctypes.byref(dark_title),ctypes.sizeof(dark_title))
        wrap=ttk.Frame(root,padding=(20,12))
        wrap.pack(fill="both",expand=True)
        footer=ttk.Frame(wrap,padding=(14,10),style="Hero.TFrame")
        footer.pack(side="bottom",fill="x",pady=(8,0))
        self.idle_button=ttk.Button(footer,text="Review idle model…",command=self.unload)
        ttk.Label(footer,textvariable=self.footer_mode,width=13,style="Activity.TLabel").pack(side="left",anchor="n")
        self.footer_label=ttk.Label(footer,textvariable=self.footer_message,wraplength=780,style="Status.TLabel")
        self.footer_label.pack(side="left",fill="x",expand=True)
        footer.bind("<Configure>",lambda event:self.footer_label.configure(wraplength=max(280,event.width-320)))
        self.status.trace_add("write",self.status_changed)
        header=ttk.Frame(wrap,padding=(14,8),style="Hero.TFrame")
        header.pack(fill="x",pady=(0,8))
        title_font=Font(root=root,family="Segoe UI Semibold",size=24)
        self.title_font=title_font
        title=ttk.Label(header,text="TabbyGUI",style="Hero.TLabel",font=title_font)
        icon_path=e.TRAY/"tabby.ico"
        if icon_path.is_file():
            from PIL import Image, ImageTk
            with Image.open(icon_path) as icon:
                size=title_font.metrics("linespace")
                artwork=icon.convert("RGBA")
                artwork.thumbnail((size,size),Image.Resampling.LANCZOS)
                self.header_icon=ImageTk.PhotoImage(artwork,master=root)
            ttk.Label(header,image=self.header_icon,style="Hero.TLabel").pack(side="left",padx=(0,9))
        title.pack(side="left")
        ttk.Label(header,textvariable=self.state,style="Status.TLabel",font=("Segoe UI Semibold",12)).pack(side="right")
        ttk.Label(wrap,textvariable=self.hardware).pack(anchor="w")
        row=ttk.Frame(wrap)
        row.pack(fill="x",pady=(8,2))
        ttk.Label(row,textvariable=self.gpu_text).pack(side="left")
        self.chart=tk.Canvas(row,height=32,width=185,bg=self.panel,highlightthickness=0)
        self.chart.pack(side="right")
        self.meter=ttk.Progressbar(wrap,maximum=100,style="Horizontal.TProgressbar")
        self.meter.pack(fill="x",pady=(0,8))
        tooltip(self.meter,"Share of total VRAM unavailable for new allocations, including memory reserved by the driver.")
        self.performance=tk.StringVar(value="Waiting for server metrics")
        ttk.Label(wrap,textvariable=self.performance).pack(anchor="w",pady=(0,8))
        book=ttk.Notebook(wrap)
        book.pack(fill="both",expand=True)
        self.tabs={}
        for title in ("Model library","Hugging Face","Benchmarks","Diagnostics","Console","Settings"):
            tab=ttk.Frame(book,padding=12)
            self.tabs[title]=tab
            book.add(tab,text=title)
        self.book=book
        from benchmarks import BenchmarkPanel
        self.bench=BenchmarkPanel(self.tabs["Benchmarks"],on_find_model=self.find_benchmark_on_hub,
                                  on_results_changed=self.update_hub_benchmarks)
        self.bench.pack(fill="both",expand=True)
        self.bench_target=(None,None)
        self.last_bench_target=None
        book.bind("<<NotebookTabChanged>>",self.tab_changed)
        from preferences import PreferencesFrame
        idle=ttk.LabelFrame(self.tabs["Settings"],text="Idle unload reminder",padding=6)
        idle.pack(fill="x",pady=(0,6))
        self.idle_input=tk.StringVar(value=str(desktop.get("idle_draft",self.idle_minutes)))
        ttk.Label(idle,text="Minutes without server log activity (0 disables)").pack(side="left")
        idle_field=ttk.Spinbox(idle,textvariable=self.idle_input,from_=0,to=10080,width=6)
        idle_field.pack(side="left",padx=8)
        tooltip(idle_field,"Show a reminder after this many minutes without server log activity. Zero disables it.")
        ttk.Button(idle,text="Save reminder",command=self.save_idle).pack(side="left")
        self.pref=PreferencesFrame(self.tabs["Settings"],on_saved=self.preference_saved,install_dir=e.ROOT)
        self.pref.status.trace_add("write",self.settings_status_changed)
        draft=desktop.get("settings_draft")
        if isinstance(draft,dict) and desktop.get("settings_root",str(e.ROOT))==str(e.ROOT):
            self.pref.restore_draft(draft)
        self.startup_model=self.pref.values["model_name"].get().replace("\\","/")
        self.pref.pack(fill="both",expand=True)
        self.library_tab()
        self.hub_tab()
        diagnostic=self.tabs["Diagnostics"]
        diag_actions=buttons(diagnostic,[("Start server",self.start_server),("Stop server",self.stop),
            ("Text test",lambda:self.test(False)),("Vision test",lambda:self.test(True)),
            ("Open API interface",lambda:webbrowser.open(e.BASE.removesuffix("/v1")+"/ui"))])
        for button,help_text in zip(diag_actions.winfo_children(),(
            "Start TabbyAPI without loading a model. Use Model library to load one afterward.",
            "Stop the tray-owned server and end active generations.",
            "Send a text request to the selected loaded model. A blank prompt uses a short arithmetic test.",
            "Send the selected image and prompt to the loaded model. The model must have vision enabled.",
            "Open the local TabbyAPI web interface in your browser.",
        )):
            tooltip(button,help_text)
        controls=ttk.LabelFrame(diagnostic,text="Local test request",padding=8)
        controls.pack(fill="x",pady=(0,8))
        self.test_options={}
        for i,(label,key,default,choices) in enumerate([
            ("Prompt","prompt","",None),("Assistant / thought prefix","response_prefix","",None),
            ("Template thinking","enable_thinking","Model default",("Model default","On","Off")),
            ("Reasoning budget (tokens)","reasoning_budget_tokens","",None),
        ]):
            caption=ttk.Label(controls,text=label)
            caption.grid(row=i,column=0,sticky="w",padx=(0,8))
            var=tk.StringVar(value=default)
            field=ttk.Combobox(controls,textvariable=var,values=choices,state="readonly") if choices else ttk.Entry(controls,textvariable=var)
            field.grid(row=i,column=1,sticky="ew",pady=2)
            self.test_options[key]=var
            help_text={"prompt":"Prompt for a local diagnostic request. These settings apply only to the test.","response_prefix":"Text appended to the rendered prompt before generation.",
                           "enable_thinking":"Request-level override for templates that accept an enable_thinking switch.",
                           "reasoning_budget_tokens":"Limit generated reasoning tokens. Blank uses the server default."}[key]
            tooltip(field,help_text)
            tooltip(caption,help_text)
        controls.columnconfigure(1,weight=1)
        ttk.Label(controls,text="The prefix is appended to this request’s rendered prompt. Use the selected model’s own thought tags.").grid(row=4,column=0,columnspan=2,sticky="w")
        self.test_image=None
        self.image_label=tk.StringVar(value="Built-in shape image")
        image_row=ttk.Frame(controls)
        image_row.grid(row=5,column=0,columnspan=2,sticky="ew",pady=4)
        choose=ttk.Button(image_row,text="Choose test image…",command=self.pick_image)
        choose.pack(side="left")
        tooltip(choose,"Choose a local PNG, JPEG, or WebP for the vision test.")
        built_in=ttk.Button(image_row,text="Use built-in",command=lambda:self.pick_image(True))
        built_in.pack(side="left",padx=5)
        tooltip(built_in,"Switch back to the built-in purple-circle test image.")
        image_label=ttk.Label(image_row,textvariable=self.image_label)
        image_label.pack(side="left")
        tooltip(image_label,"Image that will be sent with the next vision test.")
        self.diag=self.editor(diagnostic)
        tooltip(self.diag,"Shows diagnostic replies, prompt and generation speeds, optimization reports, and errors.")
        self.console_tab()
        self.root.report_callback_exception=lambda typ,val,tb:popup_message(self.root,"TabbyGUI",str(val))
        self.refresh()
        threading.Thread(target=self.monitor,daemon=True).start()
        self.drain_timer=self.root.after(120,self.drain)
        self.root.bind("<Destroy>",self.cancel_window_timers,add="+")
        self.root.protocol("WM_DELETE_WINDOW",self.close)
        self.window_position_timer=None
        root.bind("<Configure>",self.window_moved,add="+")

    def close(self):
        if self.busy and not popup_message(self.root,"Close TabbyGUI",
                "Close while an operation is running? A partial download can be resumed.", choices=("Yes","No")):
            return
        if not self.commit_sampling():return
        if self.window_position_timer is not None:
            self.root.after_cancel(self.window_position_timer)
            self.window_position_timer=None
        self.hub_context_edited()
        prefs=e.read_json(self.idle_file)
        prefs["settings_draft"]=self.pref.draft()
        prefs["settings_root"]=str(e.ROOT)
        prefs["idle_draft"]=self.idle_input.get()
        prefs["thinking_drafts"]=self.thinking_drafts
        prefs["sampling_drafts"]=self.sampling_drafts
        if self.root.state()=="normal":
            prefs["window_position"]=self.window_position()
        try:
            self.write_desktop(prefs)
        except OSError as error:
            popup_message(self.root,"Settings",f"Could not remember the Settings edits: {error}")
        self.root.destroy()

    def write_desktop(self,prefs):
        self.idle_file.parent.mkdir(parents=True,exist_ok=True)
        tmp=self.idle_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(prefs),encoding="utf-8")
        tmp.replace(self.idle_file)

    def window_position(self):
        return {"width":self.root.winfo_width(),"height":self.root.winfo_height(),
                "x":self.root.winfo_x(),"y":self.root.winfo_y()}

    def store_window_position(self):
        self.window_position_timer=None
        if self.root.state()!="normal":return
        prefs=e.read_json(self.idle_file)
        prefs["window_position"]=self.window_position()
        self.write_desktop(prefs)

    def window_moved(self,event):
        if event.widget is not self.root:return
        if self.window_position_timer is not None:
            self.root.after_cancel(self.window_position_timer)
        self.window_position_timer=self.root.after(700,self.store_window_position)

    def cancel_window_timers(self,event):
        if event.widget==self.root:
            if self.window_position_timer is not None:
                self.root.after_cancel(self.window_position_timer)
                self.window_position_timer=None
            self.cancel_hub_search()
            self.cancel_context_update()
            self.hub_search_stop.set()
            self.hub_build_stop.set()
            if self.drain_timer is not None:
                self.root.after_cancel(self.drain_timer)

    def preference_saved(self,changes):
        self.startup_model=self.pref.values["model_name"].get().replace("\\","/")
        self.status.set("Server preferences saved. Restart TabbyAPI from the tray to apply them.")
        self.pending_paths=changes
        self.pending_paths_pid=getattr(self,"server_pid",None)

    def save_idle(self):
        minutes=int(self.idle_input.get())
        if not 0<=minutes<=10080:raise ValueError("Choose 0 to 10,080 minutes.")
        prefs=e.read_json(self.idle_file)
        prefs["idle_minutes"]=minutes
        prefs.pop("idle_draft",None)
        self.write_desktop(prefs)
        self.idle_minutes=minutes
        self.last_activity=time.monotonic()
        self.status.set("Idle reminder saved. Unloading requires confirmation because another client may be using the server.")

    def show_benchmark_target(self,repo,base=None):
        self.bench_target=(repo,base)
        self.update_bench()

    def tab_changed(self,_event):
        self.update_bench()
        if self.book.index("current")==1 and hasattr(self,"hub_benchmarks"):
            if self.hub_restore is not None:
                saved,self.hub_restore=self.hub_restore,None
                self.search(restore=saved)
            self.update_hub_benchmarks()
            self.bench._load()
        if self.book.index("current")==4 and hasattr(self,"console"):
            self.refresh_console(jump=True)
        self.update_footer()

    def status_changed(self,*_):
        self.status_until=time.monotonic()+8
        self.update_footer()

    def settings_status_changed(self,*_):
        message=self.pref.status.get()
        if message and not self.busy:self.status.set(message)

    def update_footer(self):
        now=time.monotonic()
        tab=self.book.tab("current","text") if hasattr(self,"book") and self.book.select() else ""
        activity=self.status.get()
        if self.busy:
            mode,message="WORKING",activity
        elif self.server_action:
            message,deadline=self.server_action
            if now<deadline:
                mode="WORKING"
            else:
                self.server_action=None
                self.status.set("TabbyAPI has not confirmed the server request. See Console for details.")
                return
        elif activity and now<self.status_until:
            mode,message="STATUS",activity
        elif tab=="Hugging Face" and (self.hub_query_pending or self.hub_build_pending):
            mode,message="WORKING",self.hub_progress.get()
        elif tab=="Benchmarks" and self.bench.pending:
            mode,message="WORKING","Loading benchmark scores…"
        elif self.active:
            mode,message="READY",f"{self.active} is loaded."
        elif self.state.get()=="●  Server stopped":
            mode,message="STOPPED","TabbyAPI is stopped. Start it from Diagnostics or the tray."
        elif self.state.get()=="●  Server starting":
            mode,message="WORKING","Waiting for TabbyAPI to start…"
        elif self.state.get().startswith("●  Online"):
            mode,message="READY","TabbyAPI is online. No model loaded."
        else:
            mode,message="CONNECTING","Checking TabbyAPI…"
        self.footer_mode.set(mode)
        self.footer_message.set(message)

    def update_bench(self):
        if self.book.index("current")==2 and self.last_bench_target!=self.bench_target:
            self.bench.set_model(*self.bench_target)
            self.last_bench_target=self.bench_target

    def advanced(self):
        from preferences import AdvancedLoadDialog
        item=self.models.get(self.name.get(),{})
        config=e.read_json(e.MODELS/self.name.get()/"config.json")
        vision="vision configuration present" if config.get("vision_config") else "vision support unverified"
        capability=f"{item.get('format','Unknown format')} · {vision}. Template thinking and thought delimiters depend on the selected chat template."
        AdvancedLoadDialog(self.root,self.settings(),self.set_settings,
            properties=self.schema.get("ModelLoadRequest",{}).get("properties"),
            draft_properties=self.schema.get("DraftModelLoadRequest",{}).get("properties"),capability_note=capability)

    def editor(self,parent,height=10):
        box=ttk.Frame(parent)
        box.pack(fill="both",expand=True)
        text=tk.Text(box,height=height,bg=self.panel,fg=self.fg,insertbackground=self.fg,
                     selectbackground=self.text_selection,selectforeground=self.fg,
                     font=("Consolas",12),relief="flat",padx=10,pady=7,undo=True)
        bar=ttk.Scrollbar(box,command=text.yview)
        text.configure(yscrollcommand=bar.set)
        bar.pack(side="right",fill="y")
        text.pack(fill="both",expand=True)
        return text

    def library_tab(self):
        tab=self.tabs["Model library"]
        row=ttk.Frame(tab)
        row.pack(fill="x")
        self.selector=ttk.Combobox(row,textvariable=self.name,state="readonly",width=58)
        self.selector.pack(side="left",fill="x",expand=True)
        self.selector.bind("<<ComboboxSelected>>",self.select_manually)
        tooltip(self.selector,"Choose an installed model to inspect or edit its launch settings.")
        refresh=ttk.Button(row,text="Refresh",command=self.refresh_from_button)
        refresh.pack(side="left",padx=6)
        tooltip(refresh,"Rescan the folders and reload the selected model’s saved settings into the editor.")
        source=ttk.Button(row,text="Quant source ↗",command=self.source)
        source.pack(side="left")
        tooltip(source,"Open the Hugging Face repository recorded for this checkpoint.")
        model_info=ttk.Label(tab,textvariable=self.model_info)
        model_info.pack(anchor="w",pady=5)
        tooltip(model_info,"Checkpoint format, nominal weight precision, disk size and native context limit.")
        form=ttk.Frame(tab)
        form.pack(fill="x")
        items=[("Context tokens","max_seq_len"),("Cache tokens","cache_size"),("Cache bits (K,V)","cache_mode"),
               ("Chunk tokens","chunk_size"),("Batch size","max_batch_size"),("GPU reserve (MiB)","autosplit_reserve")]
        for col,(title,key) in enumerate(items):
            ttk.Label(form,text=title).grid(row=0,column=col,sticky="w")
            var=tk.StringVar()
            entry=ttk.Entry(form,textvariable=var,width=13)
            entry.grid(row=1,column=col,sticky="ew",padx=(0,6))
            form.columnconfigure(col,weight=1)
            self.fields[key]=var
            entry.bind("<FocusOut>",lambda _,k=key:self.edit_field(k))
            tooltip(entry,{"max_seq_len":"Total token window across prompt and response. -1 uses the model limit.",
                           "cache_size":"KV cache allocation. It must cover the context length.",
                           "cache_mode":"Key and value cache precision, for example 4,4. Lower precision uses less VRAM.",
                           "chunk_size":"Prompt tokens processed per chunk. Smaller chunks reduce temporary VRAM use.",
                           "max_batch_size":"Maximum requests processed in parallel. Higher values can use more VRAM.",
                           "autosplit_reserve":"MiB to reserve per GPU at load time, as a comma-separated list."}[key])
        for col,(title,key) in enumerate([("Enable vision","vision"),("Offload vision","vision_offload")]):
            self.fields[key]=tk.BooleanVar()
            check=ttk.Checkbutton(form,text=title,variable=self.fields[key],command=lambda k=key:self.edit_field(k))
            check.grid(row=2,column=col,sticky="w",pady=5)
            self.capability_controls[key]=check
            tooltip(check,"Accept image inputs when loading this model." if key=="vision" else "Keep vision weights in system RAM to reduce GPU memory use.")
        self.fields["reasoning"]=tk.BooleanVar()
        self.capability_controls["reasoning"]=ttk.Checkbutton(form,text="Parse reasoning",variable=self.fields["reasoning"],
            command=lambda:self.edit_field("reasoning"))
        self.capability_controls["reasoning"].grid(row=2,column=2,sticky="w")
        tooltip(self.capability_controls["reasoning"],"Split recognized thought tokens from the final answer. This does not enable thinking.")
        self.thinking=tk.StringVar(value="Inherit")
        ttk.Label(form,text="Template thinking").grid(row=2,column=3,sticky="e",padx=6)
        thinking=ttk.Combobox(form,textvariable=self.thinking,values=("Inherit","On","Off"),state="readonly",width=9)
        thinking.grid(row=2,column=4,sticky="w")
        thinking.bind("<<ComboboxSelected>>",lambda _:self.edit_thinking())
        self.capability_controls["thinking"]=thinking
        tooltip(thinking,"On or Off forces enable_thinking in compatible templates. Inherit removes the forced override.")
        ttk.Label(form,text="Reasoning budget").grid(row=3,column=0,sticky="w",pady=3)
        self.fields["reasoning_budget_tokens"]=tk.StringVar()
        budget=ttk.Entry(form,textvariable=self.fields["reasoning_budget_tokens"],width=13)
        budget.grid(row=3,column=1,sticky="ew",padx=(0,6))
        budget.bind("<FocusOut>",lambda _:self.edit_field("reasoning_budget_tokens"))
        self.capability_controls["reasoning_budget_tokens"]=budget
        tooltip(budget,"Maximum generated reasoning tokens. Blank inherits the default. A value of 0 ends reasoning immediately.")
        self.thinking_effort=tk.StringVar(value="Inherit")
        ttk.Label(form,text="Thinking effort").grid(row=3,column=3,sticky="e",padx=6)
        effort=ttk.Combobox(form,textvariable=self.thinking_effort,state="readonly",width=10)
        effort.grid(row=3,column=4,sticky="w")
        effort.bind("<<ComboboxSelected>>",lambda _:self.edit_thinking_effort())
        self.capability_controls["thinking_effort"]=effort
        tooltip(effort,"Force the selected reasoning effort in chat templates that support it. "
                "Inherit lets the client or model choose. The control is disabled if no levels can be verified from the template.")
        sampling=ttk.Frame(tab)
        sampling.pack(fill="x",pady=(3,5))
        self.sampler_fields={}
        for key,(title,maximum,hint) in SAMPLERS.items():
            value,forced=tk.StringVar(),tk.BooleanVar()
            self.sampler_fields[key]=(value,forced)
            ttk.Label(sampling,text=title).pack(side="left",padx=(0,5))
            field=ttk.Spinbox(sampling,textvariable=value,from_=0,to=maximum,increment=0.05,width=6,
                              command=self.commit_sampling)
            field.pack(side="left")
            field.bind("<Return>",lambda _:self.commit_sampling())
            field.bind("<FocusOut>",lambda _:self.commit_sampling())
            tooltip(field,hint+" Clear the field to return to the saved setting or inherit the server default.")
            checkbox=ttk.Checkbutton(sampling,text="Force",variable=forced,command=self.commit_sampling)
            checkbox.pack(side="left",padx=(5,17))
            tooltip(checkbox,"Override sampler values sent by the client. With Force off, this value is a fallback. "
                    "TabbyAPI cannot force a value of zero.")
        self.sampler_display={}
        self.capability_text=tk.StringVar()
        capability=ttk.Label(tab,textvariable=self.capability_text,wraplength=1000)
        capability.pack(anchor="w",pady=(0,3))
        tooltip(capability,"Capabilities detected from the model configuration and chat template. Verification applies to the saved preset.")
        actions=buttons(tab,[("Load model",self.load),("Unload",self.unload),("Save model defaults",self.save),("Advanced controls…",self.advanced),
                     ("Auto configure…",self.auto_configure),
                     ("Optimize with agent…",self.optimize_with_agent)])
        for button,help_text in zip(actions.winfo_children(),(
            "Load the selected model with the current editor settings.",
            "Release the active model from memory. This ends active generations.",
            "Save the current launch settings for the selected model only. TabbyAPI uses them on future loads of this model.",
            "Open the full editor for GPU placement, cache, draft and other native options.",
            "Find a starting preset and check it on your hardware before saving.",
            "Choose an installed agent or copy the optimization instructions.",
        )):
            tooltip(button,help_text)
        row=ttk.Frame(tab)
        row.pack(fill="x",pady=(3,6))
        ttk.Label(row,text="Named preset").pack(side="left")
        self.profiles=ttk.Combobox(row,state="readonly",width=22)
        self.profiles.pack(side="left",padx=6)
        tooltip(self.profiles,"Select an alternate launch preset saved for this model.")
        apply=ttk.Button(row,text="Apply",command=self.apply_profile)
        apply.pack(side="left")
        tooltip(apply,"Copy the selected preset into the editor for review or loading.")
        copy=ttk.Button(row,text="Save copy…",command=self.copy_profile)
        copy.pack(side="left",padx=5)
        tooltip(copy,"Store the editor settings as a named alternative.")
        ttk.Label(tab,text="Save model defaults updates this model’s TabbyAPI settings. Named presets keep alternate configurations you can apply later.",
                  wraplength=1000).pack(anchor="w",pady=(2,6))
        ttk.Label(tab,text="Launch parameters · YAML",font=("Segoe UI Semibold",12)).pack(anchor="w")
        self.yaml=self.editor(tab,8)
        tooltip(self.yaml,"Edit any supported launch setting here. Changes apply when you load or save.")
        self.yaml.bind("<FocusOut>",lambda _:self.sync_fields())

    def settings(self):
        settings=yaml.safe_load(self.yaml.get("1.0","end")) or {}
        if not isinstance(settings,dict) or any(k in settings for k in ("model_name","model","skip_queue")):
            raise ValueError("Enter load options as a YAML mapping, without a model: wrapper.")
        if settings.get("cache_size",0) and settings.get("max_seq_len",0)>settings["cache_size"]:
            raise ValueError("Cache tokens must cover the requested context.")
        return settings

    def set_settings(self,data):
        text_value(self.yaml,yaml.safe_dump(data,sort_keys=False) if data else "")
        self.sync_fields()

    def sync_fields(self):
        try:
            data=yaml.safe_load(self.yaml.get("1.0","end")) or {}
            if not isinstance(data,dict): return
            for k,var in self.fields.items():
                val=data.get(k,False if isinstance(var,tk.BooleanVar) else "")
                var.set(",".join(map(str,val)) if isinstance(val,list) else val)
            sampling=data.get("sampling")
            sampling=sampling if isinstance(sampling,dict) else {}
            for key,(field,forced) in self.sampler_fields.items():
                entry=sampling.get(key)
                entry=entry if isinstance(entry,dict) else {}
                value=entry.get("override")
                field.set(str(value) if type(value) in (int,float) else "")
                forced.set(bool(entry.get("force")))
                self.sampler_display[key]=(field.get(),forced.get())
            forced=data.get("template_vars_force") or {}
            if not isinstance(forced,dict):return
            enable=forced.get("enable_thinking")
            self.thinking.set("Inherit" if enable is None else "On" if enable else "Off")
            self.effort_choices=() if data.get("prompt_template") else self.checkpoint_effort_choices
            level=forced.get("reasoning_effort")
            self.thinking_effort.set(level if level in self.effort_choices else "Inherit")
            self.capability_controls["thinking_effort"].configure(
                values=("Inherit",*self.effort_choices),state="readonly" if self.effort_choices else "disabled")
        except yaml.YAMLError:
            pass

    def edit_field(self,k):
        data=yaml.safe_load(self.yaml.get("1.0","end")) or {}
        val=self.fields[k].get()
        if val=="":
            data.pop(k,None)
        elif k=="autosplit_reserve":
            data[k]=[int(n) for n in val.split(",")]
        else:
            data[k]=val if k in ("cache_mode","vision","vision_offload","reasoning") else int(val)
        self.set_settings(data)

    def edit_thinking(self):
        choice=self.thinking.get()
        self.edit_forced_template_var("enable_thinking",None if choice=="Inherit" else choice=="On")

    def edit_thinking_effort(self):
        choice=self.thinking_effort.get()
        if choice=="Inherit" or choice in self.effort_choices:
            self.edit_forced_template_var("reasoning_effort",None if choice=="Inherit" else choice)

    def edit_forced_template_var(self,key,value):
        model=self.name.get()
        if model not in self.models:return
        data=self.settings()
        self.set_settings(self.merge_thinking(data,{key:value}))
        draft_key=self.model_draft_key(model)
        previous=self.thinking_drafts.get(draft_key)
        changes=previous.copy() if isinstance(previous,dict) else {}
        changes[key]=value
        self.thinking_drafts[draft_key]=changes
        self.save_model_drafts()

    def commit_sampling(self):
        if not self.editor_model:return True
        changed={key:(field.get().strip(),forced.get()) for key,(field,forced) in self.sampler_fields.items()
                 if (field.get(),forced.get())!=self.sampler_display.get(key)}
        if not changed:return True
        draft_key=self.model_draft_key(self.editor_model)
        stored=self.sampling_drafts.get(draft_key)
        draft=stored.copy() if isinstance(stored,dict) else {}
        settings=self.settings()
        sampling=settings.get("sampling")
        sampling=dict(sampling) if isinstance(sampling,dict) else {}
        try:
            for key,(raw,force) in changed.items():
                title,maximum,_=SAMPLERS[key]
                if not raw:
                    draft.pop(key,None)
                    if key in self.saved_sampling:sampling[key]=self.saved_sampling[key]
                    else:sampling.pop(key,None)
                    continue
                try:value=float(raw)
                except ValueError:value=float("nan")
                if not 0<=value<=maximum:
                    raise ValueError(f"{title} must be a number from 0 to {maximum}.")
                if force and value==0:
                    raise ValueError(f"TabbyAPI can use zero as a default for {title}, but cannot force it. Turn Force off.")
                draft[key]={"override":value,"force":force}
                old=sampling.get(key)
                sampling[key]={**(old if isinstance(old,dict) else {}),**draft[key]}
        except ValueError as error:
            self.status.set(str(error))
            self.sync_fields()
            return False
        if sampling:settings["sampling"]=sampling
        else:settings.pop("sampling",None)
        if draft:self.sampling_drafts[draft_key]=draft
        else:self.sampling_drafts.pop(draft_key,None)
        self.set_settings(settings)
        self.save_model_drafts()
        return True

    def merge_model_drafts(self,settings,draft_key):
        settings=self.merge_thinking_draft(settings,draft_key)
        draft=self.sampling_drafts.get(draft_key)
        if not isinstance(draft,dict) or not draft:return settings
        result=dict(settings)
        section=result.get("sampling")
        section=dict(section) if isinstance(section,dict) else {}
        for key,entry in draft.items():
            if key not in SAMPLERS or not isinstance(entry,dict):continue
            value=entry.get("override")
            force=entry.get("force")
            if type(value) not in (int,float) or not 0<=value<=SAMPLERS[key][1] or type(force) is not bool:
                continue
            existing=section.get(key)
            section[key]={**(existing if isinstance(existing,dict) else {}),"override":value,"force":force and value!=0}
        if section:result["sampling"]=section
        return result

    @staticmethod
    def merge_thinking(data,changes):
        if not changes:return data
        data=dict(data)
        existing=data.get("template_vars_force")
        forced=dict(existing) if isinstance(existing,dict) else {}
        for key,value in changes.items():
            if value is None:forced.pop(key,None)
            else:forced[key]=value
        if forced:data["template_vars_force"]=forced
        else:data.pop("template_vars_force",None)
        return data

    def model_draft_key(self,model):
        return str((e.MODELS/model).resolve())

    def merge_thinking_draft(self,settings,draft_key):
        draft=self.thinking_drafts.get(draft_key)
        if not isinstance(draft,dict):return settings
        changes={}
        thinking=draft.get("enable_thinking")
        if "enable_thinking" in draft and (thinking is None or type(thinking) is bool):
            changes["enable_thinking"]=thinking
        effort=draft.get("reasoning_effort")
        if "reasoning_effort" in draft and (effort is None or
                (not settings.get("prompt_template") and effort in self.checkpoint_effort_choices)):
            changes["reasoning_effort"]=effort
        return self.merge_thinking(settings,changes)

    def save_model_drafts(self):
        prefs=e.read_json(self.idle_file)
        prefs["thinking_drafts"]=self.thinking_drafts
        prefs["sampling_drafts"]=self.sampling_drafts
        try:
            self.write_desktop(prefs)
        except OSError as error:
            self.status.set(f"Could not remember model edits on disk: {error}")

    def update_capabilities(self,n):
        caps=e.capabilities(e.MODELS/n)
        self.checkpoint_effort_choices=caps["thinking_effort"]
        for key,control in self.capability_controls.items():
            capability={"vision_offload":"vision","reasoning_budget_tokens":"reasoning"}.get(key,key)
            supported=caps[capability]
            control.configure(state=("readonly" if key in ("thinking","thinking_effort") else "normal") if supported else "disabled")
        labels=["Images" if caps["vision"] else "Text only"]
        if caps["thinking"]:labels.append("Thinking toggle")
        if caps["reasoning"]:labels.append("Reasoning parser")
        labels.append("Audio / video unavailable")
        label=e.optimization_status(n)
        self.last_optimization=label
        labels.append(label or "No optimization recorded")
        self.capability_text.set("  ·  ".join(labels))

    def refresh(self):
        # When the user changes model roots, wait for the tray's new server
        # process before switching the GUI over to its new filesystem view.
        pidfile=e.TRAY/"tabby.pid"
        try:pid=pidfile.read_text().strip()
        except FileNotFoundError:pid=None
        if pid and getattr(self,"server_pid",None)!=pid:
            config=yaml.safe_load((e.ROOT/"config.yml").read_text(encoding="utf-8-sig"))
            e.MODELS=e.ROOT/(((config or {}).get("model") or {}).get("model_dir") or "models")
        self.models=e.library()
        self.bench.set_library({n:(item.get("repo") or n,item.get("base_model")) for n,item in self.models.items()})
        self.selector["values"]=sorted(self.models)
        if self.name.get() not in self.models:
            preferred=next((name for name in (self.active,self.startup_model) if name in self.models),"")
            self.name.set(preferred or next(iter(sorted(self.models)),""))
        self.select()
        if pid:self.server_pid=pid

    def refresh_from_button(self):
        if not self.busy:self.status.set("Scanning the local model library…")
        self.refresh()
        if not self.busy:
            count=len(self.models)
            self.status.set(f"Model library refreshed. {count} checkpoint{'s' if count!=1 else ''} found.")

    def select_manually(self,_event):
        self.initial_model_selection=False
        self.select()
        if not self.busy:self.status.set(f"Selected {self.name.get()}")

    def select(self):
        n=self.name.get()
        if n not in self.models:return
        if n!=self.editor_model:self.commit_sampling()
        self.editor_model=n
        item=self.models[n]
        self.update_capabilities(n)
        self.show_benchmark_target(item.get("repo") or n,item.get("base_model"))
        self.model_info.set(f"{item['format']}   ·   {item['bits'] or '—'} bits   ·   {item['size']/2**30:.1f} GiB on disk   ·   Native context {item['native'] or 'unknown'}")
        f=e.MODELS/n/"tabby_config.yml"
        data=(yaml.safe_load(f.read_text(encoding="utf-8-sig")) or {}) if f.is_file() else {}
        settings=dict(data.get("model") or {})
        if data.get("draft_model"):settings["draft_model"]=data["draft_model"]
        draft_key=self.model_draft_key(n)
        def show(value):
            sampling=value.get("sampling")
            self.saved_sampling=sampling if isinstance(sampling,dict) else {}
            self.set_settings(self.merge_model_drafts(value,draft_key))
        show(settings)
        self.profiles["values"]=sorted(p.stem for p in (e.PROFILES/n).glob("*.yaml"))
        self.profiles.set("")
        def resolved(value):
            if (self.name.get()==n and self.model_draft_key(n)==draft_key
                    and self.yaml.get("1.0","end").strip()==initial):
                show(value)
        initial=self.yaml.get("1.0","end").strip()
        self.background(lambda:e.preset(n),resolved,quiet=True)

    def copy_profile(self):
        if not self.commit_sampling():return
        name=popup_message(self.root,"Save preset","Preset name",choices=("OK","Cancel"),input_text=True)
        if not name:return
        if not e.re.fullmatch(r"[\w -]{1,64}",name) or Path(name).is_reserved():
            raise ValueError("Use letters, digits, spaces, hyphens or underscores.")
        d=e.PROFILES/self.name.get()
        d.mkdir(parents=True,exist_ok=True)
        path=d/(name+".yaml")
        if path.exists() and not popup_message(self.root,"Replace preset",name,choices=("Yes","No")):return
        tmp=path.with_suffix(".tmp")
        tmp.write_text(yaml.safe_dump(self.settings(),sort_keys=False),encoding="utf-8")
        tmp.replace(path)
        self.profiles["values"]=sorted(p.stem for p in d.glob("*.yaml"))
        self.profiles.set(name)

    def apply_profile(self):
        name=self.profiles.get()
        if name:self.set_settings(yaml.safe_load((e.PROFILES/self.name.get()/(name+".yaml")).read_text(encoding="utf-8")))

    def source(self):
        url=self.models[self.name.get()]["source"]
        if url.startswith("https://huggingface.co/"):webbrowser.open(url)
        else:popup_message(self.root,"Quant source","No verified Hugging Face source was recorded for this model.")

    def save(self):
        if not self.commit_sampling():return
        n,settings=self.name.get(),self.settings()
        draft_key=self.model_draft_key(n)
        saved_draft=self.thinking_drafts.get(draft_key)
        saved_samplers=self.sampling_drafts.get(draft_key)
        def done(_):
            self.status.set("Default saved for "+n)
            if self.name.get()==n and self.model_draft_key(n)==draft_key:
                sampling=settings.get("sampling")
                self.saved_sampling=sampling if isinstance(sampling,dict) else {}
            if saved_draft is not None and self.thinking_drafts.get(draft_key) is saved_draft:
                self.thinking_drafts.pop(draft_key)
            if saved_samplers is not None and self.sampling_drafts.get(draft_key) is saved_samplers:
                self.sampling_drafts.pop(draft_key)
            self.save_model_drafts()
        self.run("Saving preset",lambda:e.save(n,settings),done)

    def load(self):
        n=self.name.get()
        if not n:raise ValueError("Select an installed model first.")
        if not self.commit_sampling():return
        if self.active==n and not popup_message(self.root,"Reload model",
                "Reload this model with the edited settings? This ends active generations.",choices=("OK","Cancel")):return
        draft_key=self.model_draft_key(n)
        draft=self.thinking_drafts.get(draft_key)
        draft=draft if isinstance(draft,dict) else {}
        settings=self.settings()

        def launch():
            payload=dict(settings)
            inherit={key for key in ("enable_thinking","reasoning_effort")
                     if key in draft and draft[key] is None
                     and key not in (settings.get("template_vars_force") or {})}
            still_forced=[]
            if inherit:
                # TabbyAPI deep merges forced variables. Omitting one cannot
                # remove a value in the server or model defaults for this load.
                defaults=e.preset(n)
                forced=defaults.get("template_vars_force") or {}
                labels={"enable_thinking":"Thinking","reasoning_effort":"Thinking effort"}
                still_forced=[label for key,label in labels.items() if key in inherit and key in forced]
                if "enable_thinking" in inherit and "force_enable_thinking" not in payload:
                    payload["force_enable_thinking"]=False
            return e.load(n,payload),still_forced

        def done(result):
            loaded,still_forced=result
            if still_forced:
                self.status.set(f"Loaded {loaded}. {' and '.join(still_forced)} still forced by saved settings. "
                                "Clear the saved override to use Inherit.")
            else:
                self.status.set("Loaded "+loaded)
        self.run("Loading "+n,launch,done)

    def unload(self):
        if not popup_message(self.root,"Unload current model",
                "Free the GPU memory used by the active model? This ends active generations.",choices=("OK","Cancel")):return
        self.run("Unloading model",lambda:e.api("/model/unload",{}),lambda _:self.status.set("Model unloaded"))

    def stop(self):
        if self.state.get()=="●  Server stopped":
            self.status.set("TabbyAPI is already stopped.")
            return
        notify_tray("stop")
        self.start_requested_until=0
        self.server_action=("Stopping TabbyAPI…",time.monotonic()+15)
        self.update_footer()

    def start_server(self):
        notify_tray("start-empty")
        self.start_requested_until=time.monotonic()+10
        self.state.set("●  Server starting")
        self.server_action=("Starting TabbyAPI without a model…",time.monotonic()+30)
        self.update_footer()

    def waiting_server_status(self):
        if time.monotonic()<self.start_requested_until:
            return "Server starting"
        try:
            pid=int((e.TRAY/"tabby.pid").read_text().strip())
            return "Server starting" if e.psutil.pid_exists(pid) else "Server stopped"
        except (OSError,ValueError):
            return "Server stopped"

    def pick_image(self,reset=False):
        path=None if reset else open_native_picker(self.root,filedialog.askopenfilename,title="Local vision test",
            filetypes=[("Images","*.png *.jpg *.jpeg *.webp")])
        if not reset and not path:return
        self.test_image=Path(path) if path else None
        self.image_label.set(self.test_image.name if self.test_image else "Built-in shape image")

    def test(self,vision):
        n=self.name.get()
        options={k:v.get() for k,v in self.test_options.items()}
        prompt=options.pop("prompt").strip()
        opts={k:v for k,v in options.items() if v and v!="Model default"}
        if "enable_thinking" in opts:opts["enable_thinking"]=opts["enable_thinking"]=="On"
        if "reasoning_budget_tokens" in opts:opts["reasoning_budget_tokens"]=int(opts["reasoning_budget_tokens"])
        image_path=self.test_image
        def done(result):
            text_value(self.diag,result)
            self.status.set(f"{'Vision' if vision else 'Text'} test finished. Reply is in Diagnostics.")
        self.run(("Running vision test on " if vision else "Running text test on ")+n,
                 lambda:e.chat(n,vision,prompt,opts,image_path),done)

    def auto_configure(self):
        from optimizer import PROFILES, optimize
        n=self.name.get()
        if self.models.get(n,{}).get("format") not in e.backend_formats():
            raise ValueError("Choose an installed EXL checkpoint supported by this server.")
        dialog=tk.Toplevel(self.root)
        dialog.withdraw()
        dialog.title("Auto configure")
        dialog.transient(self.root)
        frame=ttk.Frame(dialog,padding=16)
        frame.pack(fill="both",expand=True)
        ttk.Label(frame,text=n,wraplength=530).pack(anchor="w")
        ttk.Label(frame,text="Setup checks a bounded text prompt and, on vision models, a separate image. Longer chats with images can use more VRAM. A passing setup saves and reloads the preset. If setup fails after switching models, recovery uses the previous model’s saved settings. Reload from the editor to reapply temporary overrides.",
                  wraplength=530).pack(anchor="w",pady=8)
        profile=tk.StringVar(value="Balanced")
        for choice,description in zip(PROFILES,(
            "Smaller context with more free VRAM during inference",
            "A useful context with room for inference",
            "Try a larger context while keeping the Balanced VRAM floor",
        )):
            ttk.Radiobutton(frame,text=f"{choice} · {description}",variable=profile,value=choice).pack(anchor="w")

        def start():
            selected=profile.get()
            dialog.destroy()
            def progress(message):
                self.q.put(lambda:self.status.set(message))
            def done(report):
                if self.name.get()==n:self.select()
                text_value(self.diag,report)
                self.book.select(self.tabs["Diagnostics"])
                self.status.set(f"Preset checked, saved and reloaded · {n}")
            self.run("Auto configuring "+n,lambda:optimize(n,progress,profile=selected),done)

        actions=buttons(frame,[("Configure and test",start),("Cancel",dialog.destroy)])
        actions.winfo_children()[0].focus_set()
        dialog.bind("<Escape>",lambda _:dialog.destroy())
        center_popup(dialog,self.root)
        dialog.grab_set()

    def optimize_with_agent(self):
        from agent import choose_agent
        model=self.name.get()
        if self.models.get(model,{}).get("format") not in e.backend_formats():
            raise ValueError("Choose an installed EXL checkpoint supported by this server.")
        settings=e.read_json(self.idle_file).get("agent",{})

        def remember(values):
            prefs=e.read_json(self.idle_file)
            prefs["agent"]=values
            self.write_desktop(prefs)

        choose_agent(self.root,model,e.ROOT,settings if isinstance(settings,dict) else {},remember,self.status)

    def hub_tab(self):
        tab=self.tabs["Hugging Face"]
        self.hub_state_path=self.idle_file.with_name("hub-view.json")
        saved=e.read_json(self.hub_state_path)
        self.hub_restore=saved or None
        self.hub_search_timer=self.hub_context_timer=None
        self.hub_search_stop=threading.Event()
        self.hub_build_stop=threading.Event()
        self.hub_query_pending=self.hub_build_pending=False
        self.hub_models={}
        self.hub_model=None
        self.hub_candidates={}
        self.hub_preferred=None
        self.hub_failures=0
        context=saved.get("context")
        self.hub_context_tokens=context if type(context) is int and 256<=context<=1048576 else 4096
        cache_mode=saved.get("cache_mode")
        self.hub_cache_mode=tk.StringVar(value=cache_mode if cache_mode in e.CACHE_MODES else "4,4")
        self.hub_context_text=tk.StringVar(value=str(self.hub_context_tokens))
        self.query=tk.StringVar(value=saved.get("query",""))
        self.hub_exl3_only=tk.BooleanVar(value=saved.get("exl3_only") is True)

        row=ttk.Frame(tab)
        row.pack(fill="x")
        ttk.Label(row,text="Search Hugging Face").pack(side="left",padx=(0,8))
        entry=ttk.Entry(row,textvariable=self.query)
        entry.pack(side="left",fill="x",expand=True)
        tooltip(entry,"Search by model name or paste a Hugging Face model, quant, or revision link.")
        exl3_only=ttk.Checkbutton(row,text="With EXL3 builds",variable=self.hub_exl3_only,
                                 command=self.hub_query_edited)
        exl3_only.pack(side="right",padx=(10,0))
        tooltip(exl3_only,"Use Hugging Face's EXL3 index. Untagged builds may be missing. "
                "TabbyGUI checks the files after you select a model.")
        panes=ttk.Panedwindow(tab,orient="vertical")
        panes.pack(fill="both",expand=True)
        model_pane=ttk.Frame(panes)
        build_pane=ttk.Frame(panes)
        panes.add(model_pane,weight=4)
        panes.add(build_pane,weight=1)
        ttk.Label(model_pane,text="Models",font=("Segoe UI Semibold",12)).pack(anchor="w",pady=(8,2))
        models=ttk.Frame(model_pane)
        models.pack(fill="both",expand=True)
        self.results=tk.Listbox(models,height=8,bg=self.panel,fg=self.fg,
                                selectbackground="#12669b",exportselection=False)
        self.results.pack(side="left",fill="both",expand=True)
        model_scroll=ttk.Scrollbar(models,command=self.results.yview)
        model_scroll.pack(side="right",fill="y")
        self.results.configure(yscrollcommand=model_scroll.set)
        self.results.bind("<<ListboxSelect>>",self.hub_selection_changed)

        row=ttk.Frame(build_pane)
        row.pack(fill="x",pady=(4,4))
        ttk.Label(row,text="EXL3 builds",font=("Segoe UI Semibold",12)).pack(side="left")
        ttk.Label(row,text="Estimated fit at").pack(side="left",padx=(18,6))
        self.hub_context=ttk.Spinbox(row,from_=256,to=1048576,increment=256,width=8,
                                    textvariable=self.hub_context_text)
        self.hub_context.pack(side="left")
        ttk.Label(row,text="tokens").pack(side="left",padx=(5,0))
        self.hub_context.bind("<Return>",self.hub_context_edited)
        self.hub_context.bind("<FocusOut>",self.hub_context_edited)
        self.hub_context_text.trace_add("write",self.schedule_context_update)
        tooltip(self.hub_context,"Context for the VRAM estimates. It does not change model presets.")
        ttk.Label(row,text="KV cache").pack(side="left",padx=(16,6))
        cache=ttk.Combobox(row,textvariable=self.hub_cache_mode,values=e.CACHE_MODES,state="readonly",width=7)
        cache.pack(side="left")
        cache.bind("<<ComboboxSelected>>",self.hub_cache_changed)
        tooltip(cache,"Key and value cache precision for estimates. Actual memory can differ during inference.")

        table=ttk.Frame(build_pane)
        table.pack(fill="both",expand=True)
        columns=(("publisher","Publisher",135),("build","Build / revision",200),("bits","Bits / weight",110),
                 ("size","Download",95),("vram","Est. VRAM",95),("room","Est. free",95),("fit","Status",148))
        self.hub_table=ttk.Treeview(table,columns=tuple(col for col,_,_ in columns),
                                    show="headings",selectmode="browse",height=3)
        for col,title,width in columns:
            self.hub_table.heading(col,text=title)
            self.hub_table.column(col,width=width,minwidth=65,stretch=col=="build")
        scroll=ttk.Scrollbar(table,command=self.hub_table.yview)
        scroll.pack(side="right",fill="y")
        self.hub_table.pack(side="left",fill="both",expand=True)
        self.hub_table.configure(yscrollcommand=scroll.set)
        self.hub_table.bind("<<TreeviewSelect>>",self.hub_build_selected)
        tooltip(self.hub_table,"Est. free is calculated from total GPU capacity and the selected context and cache. "
                "Run Auto configure after downloading to check real headroom.")
        details=ttk.Frame(tab)
        details.pack(side="bottom",fill="x",before=panes)
        self.hub_progress=tk.StringVar(value="Search by model name or paste a Hugging Face link.")
        ttk.Label(details,textvariable=self.hub_progress).pack(anchor="w",pady=(5,0))
        self.note=tk.StringVar()
        ttk.Label(details,textvariable=self.note,wraplength=940).pack(anchor="w")
        actions=buttons(details,[("Download checkpoint",self.download),("Open on Hugging Face ↗",self.open_hub_source),
                             ("View benchmarks",self.view_hub_benchmarks)])
        self.hub_download,self.hub_open,self.hub_benchmarks=actions.winfo_children()
        for button in actions.winfo_children():
            button.state(["disabled"])
        self.query.trace_add("write",self.hub_query_edited)

    @staticmethod
    def quant_identity(variant):
        return (variant["repo"],variant["ref"],variant["revision"],variant["label"])

    def save_hub_view(self):
        view={"query":self.query.get(),"context":self.hub_context_tokens,"cache_mode":self.hub_cache_mode.get(),
              "exl3_only":self.hub_exl3_only.get()}
        if self.hub_model:
            view["model"]=self.hub_model
        if self.hub_preferred:
            view["quant"]=self.hub_preferred
        elif not self.hub_build_pending and (selected:=self.selected_hub_build()):
            view["quant"]=self.quant_identity(selected)
        if self.hub_restore:
            for key in ("model","repo","quant"):
                if key in self.hub_restore:view.setdefault(key,self.hub_restore[key])
        try:
            self.hub_state_path.parent.mkdir(parents=True,exist_ok=True)
            temporary=self.hub_state_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(view),encoding="utf-8")
            temporary.replace(self.hub_state_path)
        except OSError as error:
            self.status.set(f"Could not save Hugging Face view: {error}")

    def hub_query_edited(self,*_):
        self.hub_restore=None
        self.hub_search_stop.set()
        self.hub_build_stop.set()
        self.clear_hub_results()
        self.save_hub_view()
        self.cancel_hub_search()
        self.hub_search_timer=self.root.after(350,self.run_hub_search)

    def cancel_hub_search(self):
        if self.hub_search_timer is not None:
            self.root.after_cancel(self.hub_search_timer)
            self.hub_search_timer=None

    def cancel_context_update(self):
        if self.hub_context_timer is not None:
            self.root.after_cancel(self.hub_context_timer)
            self.hub_context_timer=None

    def schedule_context_update(self,*_):
        self.cancel_context_update()
        self.hub_context_timer=self.root.after(220,self.hub_context_edited)

    def hub_context_edited(self,_event=None):
        self.cancel_context_update()
        try:
            context=int(self.hub_context.get())
            if not 256<=context<=1048576:raise ValueError()
        except ValueError:
            self.note.set("Enter a context from 256 to 1,048,576 tokens.")
            return
        if context!=self.hub_context_tokens:
            self.hub_context_tokens=context
            self.save_hub_view()
        self.rank_variants()

    def hub_cache_changed(self,_event):
        self.save_hub_view()
        self.rank_variants()

    def run_hub_search(self):
        self.hub_search_timer=None
        self.search()

    def clear_hub_results(self):
        self.results.delete(0,"end")
        self.hub_models.clear()
        self.hub_model=None
        self.hub_preferred=None
        self.hub_candidates.clear()
        self.hub_table.delete(*self.hub_table.get_children())
        self.hub_query_pending=self.hub_build_pending=False
        self.hub_progress.set("Search by model name or paste a Hugging Face link.")
        self.variant_note()

    def search(self,restore=None,select_first=False):
        self.hub_search_stop.set()
        self.hub_build_stop.set()
        self.hub_search_stop=stop=threading.Event()
        self.clear_hub_results()
        query=self.query.get().strip()
        exl3_only=self.hub_exl3_only.get()
        if not query and not exl3_only:
            return
        self.hub_query_pending=True
        self.hub_progress.set("Searching Hugging Face…")
        preferred=(restore or {}).get("model") or (restore or {}).get("repo")
        old_quant=(restore or {}).get("quant")
        self.update_footer()

        def publish(model,direct):
            self.q.put(lambda:self.hub_model_found(stop,model,direct,preferred,old_quant,select_first))

        def work():
            try:
                e.discover_hub_models(query,publish,stop.is_set,exl3_only=exl3_only)
            except (OSError,ValueError,e.requests.RequestException,e.HfHubHTTPError) as error:
                self.q.put(lambda text=str(error):complete(text))
            else:
                self.q.put(lambda:complete(None))

        def complete(error):
            if stop.is_set():return
            self.hub_query_pending=False
            if error:
                self.hub_progress.set("Could not search Hugging Face. Check the name or connection.")
                text_value(self.diag,error)
            elif not self.hub_models:
                self.hub_progress.set("No indexed EXL3 builds found. Clear the filter to search all models."
                                      if exl3_only else "No model found. Try a shorter name or paste a repository link.")
            elif not self.hub_model and restore:
                model=next(iter(self.hub_models))
                self.select_hub_model(model,old_quant)
            elif not self.hub_model:
                self.hub_progress.set(f"{len(self.hub_models)} models found. Select one to see its builds.")
            self.update_footer()

        threading.Thread(target=work,daemon=True).start()

    def hub_model_found(self,stop,model,direct,preferred,old_quant,select_first):
        if stop.is_set() or model in self.hub_models:return
        self.hub_models[model]=direct
        self.results.insert("end",model)
        if not self.hub_model and (direct or model==preferred or select_first or self.query.get().strip()==model):
            self.select_hub_model(model,old_quant if preferred else None)
        elif not self.hub_model:
            self.hub_progress.set(f"{len(self.hub_models)} models found so far. Select one to see its builds.")

    def hub_selection_changed(self,_event):
        indices=self.results.curselection()
        if indices:self.select_hub_model(self.results.get(indices[0]))

    def select_hub_model(self,model,preferred=None):
        if model==self.hub_model:return
        self.hub_build_stop.set()
        self.hub_build_stop=stop=threading.Event()
        self.hub_model=model
        self.hub_preferred=tuple(preferred) if isinstance(preferred,(tuple,list)) and len(preferred)==4 else None
        self.hub_candidates.clear()
        self.hub_table.delete(*self.hub_table.get_children())
        self.hub_failures=0
        self.hub_build_pending=True
        index=list(self.hub_models).index(model)
        self.results.selection_clear(0,"end")
        self.results.selection_set(index)
        self.results.see(index)
        self.hub_progress.set(f"Checking {model} for EXL3 builds…")
        self.variant_note()
        self.save_hub_view()
        self.update_footer()
        direct=self.hub_models[model]

        def publish(build,linked):
            self.q.put(lambda:self.hub_build_found(stop,model,build,linked))

        def work():
            try:
                failures=e.discover_hub_builds(model,direct,publish,stop.is_set)
            except (OSError,ValueError,e.requests.RequestException,e.HfHubHTTPError) as error:
                self.q.put(lambda text=str(error):complete(0,text))
            else:
                self.q.put(lambda:complete(failures,None))

        def complete(failures,error):
            if stop.is_set():return
            self.hub_build_pending=False
            self.hub_failures=failures
            if error:
                text_value(self.diag,error)
                self.hub_progress.set("Some builds could not be checked. See Diagnostics for details.")
            else:
                tail=f" · {failures} checks unavailable" if failures else ""
                if self.hub_candidates:
                    summary=f"{len(self.hub_candidates)} EXL3 builds found"
                else:
                    summary="No complete EXL3 build found"
                self.hub_progress.set(summary+tail)
            self.save_hub_view()
            self.update_footer()

        threading.Thread(target=work,daemon=True).start()

    def hub_build_found(self,stop,model,build,linked):
        if stop.is_set():return
        parent=build.get("base_model")
        linked=linked or parent==model or build["repo"]==model
        if parent and parent!=model and not linked and build["repo"]!=(self.hub_models[model] or (None,))[0]:
            return
        key=json.dumps(self.quant_identity(build))
        self.hub_candidates[key]=(build,linked)
        self.rank_variants()
        self.hub_progress.set(f"{len(self.hub_candidates)} EXL3 builds found · checking other repositories and revisions…")

    def selected_hub_build(self):
        selected=self.hub_table.selection()
        return self.hub_candidates.get(selected[0],(None,False))[0] if selected else None

    def hub_build_selected(self,_event):
        build=self.selected_hub_build()
        # Tk also emits this event after programmatic default selections.
        if build and self.hub_table.selection()[0]!=getattr(self,"hub_auto_row",None):
            self.hub_preferred=self.quant_identity(build)
            self.save_hub_view()
        self.variant_note()

    def rank_variants(self):
        if not self.hub_model:return
        context=self.hub_context_tokens
        mode=self.hub_cache_mode.get()
        eligible=[build for build,linked in self.hub_candidates.values() if linked]
        recommended,_=e.recommendation(eligible,self.gpus,context,mode)
        self.hub_recommended=recommended
        ordered=sorted(self.hub_candidates.items(),key=lambda item:(
            item[1][0] is not recommended,not item[1][1],-(item[1][0]["bits"] or 0),item[1][0]["bytes"]))
        for index,(key,(build,linked)) in enumerate(ordered):
            used,free=e.vram_estimate(build,self.gpus,context,mode)
            display=lambda number: "—" if number is None else f"{number/2**30:.1f} GiB"
            publisher,slug=build["repo"].split("/",1)
            label=slug if build["ref"]=="main" else build["ref"]+" · "+slug
            if build["label"]!=".":label+=" / "+build["label"]
            state=("Recommended" if build is recommended else "Possible match" if not linked else
                   "Context too long" if isinstance(build["native"],int) and context>build["native"] else
                   "Low headroom" if free is not None and free<e.VRAM_RESERVE_BYTES else "File check passed")
            values=(publisher,label,build["bits"] or "—",display(build["bytes"]),display(used),display(free),state)
            if self.hub_table.exists(key):
                self.hub_table.item(key,values=values)
                self.hub_table.move(key,"",index)
            else:
                self.hub_table.insert("",index,iid=key,values=values)
        if ordered:
            direct=self.hub_models[self.hub_model]
            automatic=next((key for key,(build,_) in ordered
                            if direct and build["repo"]==direct[0] and (not direct[1] or
                            direct[1] in (build["ref"],build["revision"]))),ordered[0][0])
            selected=next((key for key,(build,_) in ordered if self.quant_identity(build)==self.hub_preferred),None)
            self.hub_auto_row=automatic if not selected else None
            target=selected or automatic
            if self.hub_table.selection()!=(target,):
                self.hub_table.selection_set(target)
        self.variant_note()

    def variant_note(self):
        build=self.selected_hub_build()
        self.hub_download.state(["!disabled"] if build else ["disabled"])
        self.hub_open.state(["!disabled"] if self.hub_model else ["disabled"])
        self.update_hub_benchmarks()
        if not build:
            self.note.set("")
            return
        self.note.set(f"{build['repo']} · {build['architecture']} · commit {build['revision'][:10]}"
                      + (f" · {build['native']:,} native context" if build["native"] else "")
                      + (" · Vision metadata" if build["vision"] else "")
                      + ("\nRecommended: highest bits per weight among linked builds with at least 3 GiB estimated free."
                         if build is getattr(self,"hub_recommended",None) else ""))

    def find_benchmark_on_hub(self,identity):
        self.query.set(identity.split(" (",1)[0])
        self.cancel_hub_search()
        self.book.select(self.tabs["Hugging Face"])
        self.search(select_first=True)

    def hub_benchmark_target(self):
        return self.hub_model or "",None

    def update_hub_benchmarks(self):
        if hasattr(self,"hub_benchmarks"):
            matches=self.bench.matching_boards(*self.hub_benchmark_target())
            self.hub_benchmarks.state(["!disabled"] if matches else ["disabled"])

    def view_hub_benchmarks(self):
        repo,base=self.hub_benchmark_target()
        matches=self.bench.matching_boards(repo,base)
        if not matches:return
        if self.bench.board.get() not in ("All leaderboards",*matches):
            self.bench.board.set("All leaderboards")
        self.bench.scope.set("Selected model")
        self.show_benchmark_target(repo,base)
        self.book.select(self.tabs["Benchmarks"])
        self.bench._load()

    def open_hub_source(self):
        build=self.selected_hub_build()
        if build:
            webbrowser.open(e.hub_url(build["repo"],build["revision"],build["label"]))
        elif self.hub_model:
            webbrowser.open(e.hub_url(self.hub_model))

    def download(self):
        v=self.selected_hub_build()
        if not v:return
        if not popup_message(self.root,"Download checkpoint",
                f"{v['repo']}\n{v['ref']} · {v['format']} · {v['bytes']/2**30:.2f} GiB\n\nInstall into {e.MODELS}?",
                choices=("OK","Cancel")):
            return

        def done(n):
            self.name.set(n)
            self.initial_model_selection=False
            self.refresh()
            self.book.select(0)
            self.status.set("Installed " + n)
            if self.models.get(n,{}).get("format") in e.backend_formats():
                self.auto_configure()

        self.run("Starting download",lambda:e.install(v,lambda msg:self.q.put(lambda:self.status.set(msg))),done)


    def background(self,action,done,quiet=False):
        def worker():
            try:
                result=action()
                self.q.put(lambda:done(result))
            except Exception as ex:
                if not quiet:self.q.put(lambda s=str(ex):self.error(s))
        threading.Thread(target=worker,daemon=True).start()

    def run(self,label,action,done):
        if self.busy:raise ValueError("Wait for the current operation to finish.")
        self.busy=True
        self.status.set(label+"…")
        def completed(value):
            self.busy=False
            self.status.set(label+" complete")
            done(value)
        self.background(action,completed)

    def error(self,s):
        self.busy=False
        msg=("Insufficient GPU memory. Lower the context or cache size, enable supported offload, or free VRAM."
             if "insufficient vram" in s.lower() or "out of memory" in s.lower() else
             "TabbyAPI is unreachable. Start the server from Diagnostics or the tray."
             if "Failed to establish" in s or "actively refused" in s else s[:220])
        self.status.set(msg)
        text_value(self.diag,s)
        popup_message(self.root,"TabbyGUI",msg)

    def monitor(self):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as cpu_key:
                cpu=winreg.QueryValueEx(cpu_key,"ProcessorNameString")[0].strip()
        except OSError:cpu=platform.processor()
        ram=e.psutil.virtual_memory().total/2**30
        while True:
            try:gpus=e.devices()
            except Exception:gpus=[]
            try:
                record=e.active_model()
                active=record.get("id","")
                state=active or "Online · no model loaded"
                if not self.schema:
                    response=e.requests.get(e.BASE.removesuffix("/v1")+"/openapi.json",timeout=(2,4))
                    if response.ok:self.schema=response.json().get("components",{}).get("schemas",{})
            except Exception:
                record,active,state={},"",self.waiting_server_status()
            self.q.put(lambda g=gpus,a=active,s=state,r=record:self.metrics(g,a,s,cpu,ram,r))
            time.sleep(2)

    def metrics(self,gpus,active,state,cpu,ram,record):
        capacity_changed=tuple(gpu.total_mib for gpu in gpus)!=tuple(gpu.total_mib for gpu in self.gpus)
        self.gpus,self.active=gpus,active
        if capacity_changed and self.hub_candidates:self.rank_variants()
        if self.initial_model_selection:
            self.initial_model_selection=False
            if active in self.models and active!=self.name.get():
                self.name.set(active)
                self.select()
        if state not in ("Server starting","Server stopped"):
            self.start_requested_until=0
        fmt=self.models.get(active,{}).get("format","")
        self.state.set("●  "+state+(" · "+fmt if fmt else ""))
        if self.server_action:
            action,_=self.server_action
            stopped=state=="Server stopped"
            online=state not in ("Server starting","Server stopped")
            if (action.startswith("Stopping") and stopped) or (action.startswith("Starting") and online):
                self.server_action=None
                if not self.busy:self.status.set("TabbyAPI stopped." if stopped else "TabbyAPI is online.")
        self.update_footer()
        self.hardware.set(f"{cpu}   ·   {e.psutil.cpu_count()} logical CPUs   ·   {ram:.1f} GiB RAM")
        if gpus:
            self.gpu_text.set("    |    ".join(
                f"{gpu.name}   ·   {gpu.used_mib/1024:.1f} / {gpu.total_mib/1024:.1f} GiB used"
                f"   ·   {gpu.free_mib/1024:.2f} GiB free ({gpu.free_mib:,} MiB)" for gpu in gpus))
            ratio=1-gpus[0].free_mib/gpus[0].total_mib
            self.meter["value"]=100*ratio
            self.history.append(ratio)
            self.chart.delete("all")
            points=[coord for i,v in enumerate(self.history) for coord in (i*2.5,30-v*28)]
            if len(points)>=4:self.chart.create_line(*points,fill=self.accent,width=2)
        else:self.gpu_text.set("NVIDIA telemetry unavailable")
        ctx=record.get("max_model_len") or (record.get("meta") or {}).get("n_ctx")
        context=f"Active context  {ctx:,} tokens" if ctx else "Active context  —"
        util=f"GPU utilization  {gpus[0].utilization}%" if gpus else "GPU utilization  —"
        self.performance.set(f"{context}     ·     {util}     ·     System RAM  {e.psutil.virtual_memory().percent:.0f}% used")
        if self.idle_minutes and active and not self.busy:
            latest=max((p.stat().st_mtime_ns for p in (e.TRAY/"logs").glob("tabby-*.log")),default=0)
            marker=(active,latest)
            if marker!=self.activity_marker:
                self.activity_marker=marker
                self.last_activity=time.monotonic()
            due=bool(latest and time.monotonic()-self.last_activity>=self.idle_minutes*60)
        else:
            self.last_activity=time.monotonic()
            due=False
        if due and not self.idle_button.winfo_manager():
            self.idle_button.pack(side="right")
        elif not due and self.idle_button.winfo_manager():self.idle_button.pack_forget()
        if hasattr(self,"pending_paths") and state not in ("Server starting","Server stopped"):
            pidfile=e.TRAY/"tabby.pid"
            try:pid=pidfile.read_text().strip()
            except OSError:pid=None
            if pid and pid!=self.pending_paths_pid:
                self.refresh()
                if self.server_pid==pid:del self.pending_paths
        if self.book.index("current")==4:self.refresh_console()
        n=self.name.get()
        if n in self.models and e.optimization_status(n)!=getattr(self,"last_optimization",""):
            self.update_capabilities(n)

    def refresh_console(self,jump=False):
        chunks=[]
        paths=[]
        for ext in ("out","err"):
            paths.extend(sorted((e.TRAY/"logs").glob(f"*.{ext}.log"),key=lambda f:f.stat().st_mtime)[-1:])
        for path in sorted(paths,key=lambda f:f.stat().st_mtime):
            try:
                with path.open("rb") as stream:
                    stream.seek(max(0,path.stat().st_size-48000))
                    output=stream.read().decode(errors="replace")
            except OSError:
                continue
            output=e.re.sub(r"(?im)((?:api key is:|admin key is:|/ui/#key=)\s*)[a-f0-9]+(?:\r?\n[ \t]+[a-f0-9]+(?=\r?$))*",r"\1[hidden]",output)
            output=re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]","",output)
            if output.strip():chunks.append(path.name+"\n"+output.rstrip())
        logs="\n\n".join(chunks) or "No TabbyAPI output yet."
        if not jump and self.console.tag_ranges("sel"):
            return
        follow=jump or self.console.yview()[1]>=.99
        position=self.console.yview()[0]
        if self.last_log!=logs:
            self.console.configure(state="normal")
            text_value(self.console,logs)
            self.console.tag_remove("log_link","1.0","end")
            self.console_links={}
            for start,end,label,target in console_links(logs):
                first=self.console.index(f"1.0 + {start} chars")
                last=self.console.index(f"1.0 + {end} chars")
                self.console.tag_add("log_link",first,last)
                self.console_links[first]=(label,target)
            self.console.configure(state="disabled")
            self.last_log=logs
            if not follow:self.console.yview_moveto(position)
        if follow:
            self.console.mark_set("insert","end-1c")
            self.console.yview_moveto(1)
            self.console.after_idle(lambda:self.console.yview_moveto(1))

    def console_tab(self):
        tab=self.tabs["Console"]
        ttk.Label(tab,text="Click a web link to open it or an IP address to copy it. Right-click for more options.").pack(anchor="w",pady=(0,6))
        self.console=self.editor(tab)
        self.console.configure(state="disabled",undo=False)
        self.console_links={}
        self.console_context_menu=tk.Menu(self.console,tearoff=False)
        self.console.tag_configure("log_link",foreground=self.accent,underline=True)
        self.console.tag_raise("sel")
        self.console.tag_bind("log_link","<Enter>",lambda _:self.console.configure(cursor="hand2"))
        self.console.tag_bind("log_link","<Leave>",lambda _:self.console.configure(cursor="xterm"))
        self.console.bind("<ButtonPress-1>",self.console_press)
        self.console.bind("<ButtonRelease-1>",self.console_release)
        self.console.bind("<Button-3>",self.console_menu)
        self.console.bind("<Control-a>",self.console_select_all)
        self.console.bind("<Control-A>",self.console_select_all)

    def console_link_at(self,event):
        index=self.console.index(f"@{event.x},{event.y}")
        bounds=self.console.tag_prevrange("log_link",f"{index} + 1 chars")
        if bounds and self.console.compare(index,"<",bounds[1]):
            return self.console_links.get(str(bounds[0]))
        return None

    def console_press(self,event):
        self.console_click=(event.x,event.y,self.console_link_at(event))

    def console_release(self,event):
        start=getattr(self,"console_click",None)
        link=self.console_link_at(event)
        if start and link and link==start[2] and abs(event.x-start[0])+abs(event.y-start[1])<5:
            label,target=link
            if target:webbrowser.open(target)
            else:self.copy_console_text(label,"Address copied.")

    def copy_console_text(self,value,message="Console text copied."):
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        if not self.busy:self.status.set(message)

    def console_select_all(self,_event=None):
        self.console.tag_add("sel","1.0","end-1c")
        return "break"

    def console_menu(self,event):
        menu=self.console_context_menu
        menu.delete(0,"end")
        link=self.console_link_at(event)
        if link:
            label,target=link
            if target:menu.add_command(label="Open link",command=lambda:webbrowser.open(target))
            menu.add_command(label="Copy link" if target else "Copy address",
                             command=lambda:self.copy_console_text(target or label))
            menu.add_separator()
        ranges=self.console.tag_ranges("sel")
        selection=self.console.get(*ranges) if ranges else ""
        menu.add_command(label="Copy selection",state="normal" if selection else "disabled",
                         command=lambda:self.copy_console_text(selection))
        menu.add_command(label="Copy all",command=lambda:self.copy_console_text(self.console.get("1.0","end-1c")))
        menu.add_command(label="Select all",command=self.console_select_all)
        try:
            menu.tk_popup(event.x_root,event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def drain(self):
        self.drain_timer=None
        try:
            for _ in range(30):
                try:callback=self.q.get_nowait()
                except queue.Empty:break
                callback()
            if kernel.WaitForSingleObject(show_event,0)==0:
                self.root.state("normal")
                self.root.lift()
                self.root.attributes("-topmost", True)
                self.root.after(300,lambda:self.root.attributes("-topmost",False))
                self.root.focus_force()
        finally:
            if self.root.winfo_exists():
                self.drain_timer=self.root.after(150,self.drain)

if __name__=="__main__":
    show_event=event("show")
    if ctypes.get_last_error()==183:
        kernel.SetEvent(show_event)
    else:
        root=tk.Tk()
        try:
            app=Window(root)
        except Exception:
            import traceback
            report=Path(os.environ.get("LOCALAPPDATA",e.TRAY))/"TabbyGUI"/"startup-error.log"
            report.parent.mkdir(parents=True,exist_ok=True)
            report.write_text(traceback.format_exc(),encoding="utf-8")
            messagebox.showerror("TabbyGUI could not start",f"Diagnostic details were saved to:\n{report}")
            raise
        root.mainloop()
