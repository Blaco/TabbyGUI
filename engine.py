"""Local TabbyAPI adapter and Hugging Face artifact discovery."""
import json
import hashlib
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import NamedTuple
from urllib.parse import quote, unquote, urlsplit

import psutil
import requests
import yaml
from huggingface_hub import HfApi, hf_hub_download, hf_hub_url
from huggingface_hub.errors import HfHubHTTPError
from huggingface_hub.utils import build_hf_headers
from jinja2 import Environment, TemplateSyntaxError, nodes

TRAY = Path(__file__).resolve().parent
_configured_root = os.environ.get("TABBYAPI_ROOT")
if not _configured_root:
    _root_file = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "TabbyGUI" / "tabbyapi-root.txt"
    try:
        _configured_root = _root_file.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        pass
ROOT = Path(_configured_root).expanduser() if _configured_root else TRAY.parent / "tabbyAPI"
if not (ROOT / "config.yml").is_file():
    sibling = TRAY.parent / "TabbyAPI"
    if (sibling / "config.yml").is_file():
        ROOT = sibling
CONFIG = yaml.safe_load((ROOT / "config.yml").read_text(encoding="utf-8-sig")) or {}
MODELS = ROOT / ((CONFIG.get("model") or {}).get("model_dir") or "models")
PORT = int((CONFIG.get("network") or {}).get("port") or 5000)
if not 1 <= PORT <= 65535:
    raise ValueError("Choose a TabbyAPI port from 1 to 65535 in config.yml.")
BASE = f"http://127.0.0.1:{PORT}/v1"
PROFILES = TRAY / "presets"
HUB = HfApi()

def api(path, body=None, *, admin=True, **params):
    keys = yaml.safe_load((ROOT / "api_tokens.yml").read_text(encoding="utf-8-sig"))
    key = keys["admin_key" if admin else "api_key"]
    headers={"Authorization": f"Bearer {key}"}
    if admin:headers["x-admin-key"]=key
    # Keep local admin headers away from system proxies and .netrc overrides.
    with requests.Session() as local:
        local.trust_env = False
        response = local.request("GET" if body is None else "POST", BASE + path, allow_redirects=False,
            headers=headers, params=params, json=body, timeout=(4, 900))
    if not 200 <= response.status_code < 300:
        try:
            detail = response.json().get("detail") or response.json().get("error") or response.text
        except ValueError:
            detail = response.text
        raise ValueError(str(detail)[:1500])
    if "text/event-stream" in response.headers.get("Content-Type", ""):
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        for e in events:
            if "error" in e:
                raise ValueError(str(e["error"].get("message", e["error"])))
        if not any(e.get("status") == "finished" and e.get("model_type") == "model" for e in events):
            raise ValueError("The loader ended before confirming completion.")
        return events[-1]
    return response.json() if response.content else None

def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def checkpoint_chat_template(directory):
    try:
        return (directory/"chat_template.jinja").read_text(encoding="utf-8-sig")
    except (OSError,UnicodeError):
        template=read_json(directory/"tokenizer_config.json").get("chat_template")
        if isinstance(template,list):
            template=next((row.get("template") for row in template
                           if isinstance(row,dict) and row.get("name")=="default"),None)
        elif isinstance(template,dict):
            template=template.get("default")
        return template if isinstance(template,str) else ""


@lru_cache(maxsize=64)
def confirmed_effort_levels(template):
    if not re.search(r"\breasoning_effort\b",template):
        return ()
    try:
        tree=Environment(extensions=["jinja2.ext.loopcontrols","jinja2.ext.do"]).parse(template)
    except TemplateSyntaxError:
        return ()
    aliases={"reasoning_effort"}
    literals={}
    for assignment in tree.find_all(nodes.Assign):
        if not isinstance(assignment.target,nodes.Name):
            continue
        value=assignment.node
        if isinstance(value,(nodes.List,nodes.Tuple)):
            literals[assignment.target.name]=value
        while isinstance(value,nodes.Filter) and value.name in ("default","d"):
            value=value.node
        if isinstance(value,nodes.Name) and value.name in aliases:
            aliases.add(assignment.target.name)

    def values(node):
        if isinstance(node,nodes.Name):
            node=literals.get(node.name)
        items=node.items if isinstance(node,(nodes.List,nodes.Tuple)) else [node]
        if not all(isinstance(item,nodes.Const) and isinstance(item.value,str) for item in items):
            return ()
        return tuple(item.value for item in items if re.fullmatch(r"[a-zA-Z0-9_-]{1,32}",item.value))

    allowed=[]
    handled=[]
    for branch in tree.find_all(nodes.If):
        compare=branch.test
        if not isinstance(compare,nodes.Compare) or len(compare.ops)!=1:
            continue
        left,op=compare.expr,compare.ops[0]
        right=op.expr
        if op.op=="eq" and isinstance(right,nodes.Name) and right.name in aliases:
            left,right=right,left
        if not isinstance(left,nodes.Name) or left.name not in aliases:
            continue
        rejects=any(isinstance(call.node,nodes.Name) and call.node.name=="raise_exception"
                    for statement in branch.body for call in statement.find_all(nodes.Call))
        if op.op=="notin" and rejects and isinstance(right,(nodes.List,nodes.Tuple,nodes.Name)):
            allowed.append(set(values(right)))
        elif op.op in ("eq","in") and not rejects:
            handled.extend(values(right))
    verified=set.intersection(*allowed) if allowed else set(handled)
    order=("none","no_think","minimal","low","medium","high","xhigh","max")
    return tuple(sorted(verified,key=lambda level:(order.index(level) if level in order else len(order),level)))


def capabilities(directory):
    cfg=read_json(directory/"config.json")
    processor=read_json(directory/"processor_config.json")
    template=checkpoint_chat_template(directory)
    template=re.sub(r"{#.*?#}","",template,flags=re.S)
    return {"thinking":bool(re.search(r"\benable_thinking\b",template)),
            "thinking_effort":confirmed_effort_levels(template),
            "reasoning":any(token in template for token in ("<think>","<|channel>","reasoning_content")),
            "vision":bool(cfg.get("vision_config") or processor.get("image_processor"))}

def optimization_status(name):
    folder=MODELS/name
    marker=read_json(folder/"tabbygui-optimization.json")
    if not marker:return ""
    recorded=marker.get("fingerprint")
    if recorded:
        current=optimization_fingerprint(name)
    else:  # Read markers written by earlier TabbyGUI versions.
        recorded=marker.get("sha256")
        try:
            current=hashlib.sha256((folder/"tabby_config.yml").read_bytes()).hexdigest()
        except OSError:
            current=""
    label={"Codex":"Codex verified","Agent":"Agent verified"}.get(marker.get("source"),"Hardware checked")
    if recorded!=current:return label+" · changed since check"
    details=[]
    if isinstance(marker.get("context"),int):details.append(f"{marker['context']:,} tokens")
    if marker.get("cache_mode"):details.append(f"{marker['cache_mode']} KV")
    stress=marker.get("near_full_stress") or {}
    if stress.get("passed"):details.append("near-full stress checked")
    elif isinstance(marker.get("tested_prompt_tokens"),int):details.append(f"{marker['tested_prompt_tokens']:,}-token text probe")
    if marker.get("vision_tested"):details.append("vision checked")
    elif marker.get("text_tested"):details.append("text checked")
    return label+(" · "+" · ".join(details) if details else "")

def optimization_fingerprint(name):
    folder=MODELS/name
    digest=hashlib.sha256()
    for relative in ("tabby_config.yml","config.json","quantization_config.json","tokenizer_config.json",
                     "processor_config.json","preprocessor_config.json"):
        path=folder/relative
        digest.update(relative.encode())
        try:digest.update(path.read_bytes())
        except OSError:pass
    try:
        for path in sorted((p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in {".safetensors",".pt",".bin"}),key=lambda p:p.as_posix().casefold()):
            stat=path.stat()
            digest.update(f"{path.relative_to(folder).as_posix()}:{stat.st_size}:{stat.st_mtime_ns}".encode())
    except OSError:
        digest.update(b"incomplete-file-scan")
    return digest.hexdigest()

def record_optimization(name,source,details=None):
    folder=MODELS/name
    target=folder/"tabbygui-optimization.json"
    temp=target.with_suffix(".tmp")
    marker={"source":source,"fingerprint":optimization_fingerprint(name),**(details or {})}
    previous=read_json(target)
    if previous.get("fingerprint")==marker["fingerprint"] and previous.get("near_full_stress"):
        marker.setdefault("near_full_stress",previous["near_full_stress"])
    temp.write_text(json.dumps(marker,indent=2)+"\n",encoding="utf-8")
    temp.replace(target)

def card_upstream(directory):
    card=directory/"README.md"
    try:
        with card.open(encoding="utf-8-sig") as stream:
            header=re.match(r"^---\s*\n(.*?)\n---\s*(.*)",stream.read(65536),re.S)
        if not header:return None
        models=(yaml.safe_load(header[1]) or {}).get("base_model")
        models=[models] if isinstance(models,str) else models or []
        valid=[m for m in models if isinstance(m,str) and REPO_ID.fullmatch(m)]
        if len(valid)==1:return valid[0]
        link=re.search(r"(?:export|quantization|conversion|re-quant)\s+of\s+\[[^\]]+\]\(https://huggingface\.co/([\w.-]+/[\w.-]+)\)",
                       header[2],re.I)
        return link[1] if link and link[1] in valid else None
    except (OSError, UnicodeError, ValueError, yaml.YAMLError, AttributeError):
        return None

def library():
    result = {}
    shortcuts = defaultdict(set)
    for f in MODELS.glob("*.url"):
        try:
            match = re.search(r"(?im)^URL=(https://huggingface\.co/[^\r\n]+)", f.read_text(errors="ignore"))
            if match:
                repo, ref = hub_target(match[1])
                if REPO_ID.fullmatch(repo):
                    url = hub_url(repo, ref)
                    shortcuts[repo.split("/")[-1].casefold()].add(url)
                    shortcuts[f.stem.casefold()].add(url)
        except (OSError, ValueError):
            continue

    def visit(directory, depth):
        try:
            entries = sorted(directory.iterdir(), key=lambda entry: entry.name.casefold())
        except OSError:
            return
        for d in entries:
            if d.name.startswith("."):
                continue
            if d.is_file() and d.suffix.lower() == ".gguf":
                result[d.relative_to(MODELS).as_posix()] = dict(
                    format="GGUF", bits=None, source="", native=None, size=d.stat().st_size)
            if not d.is_dir():
                continue
            cfg = read_json(d / "config.json")
            try:
                assets = [f for f in d.iterdir() if f.is_file()]
            except OSError:
                continue
            weights = [f for f in assets if f.suffix.lower() in {".safetensors", ".gguf"}]
            if not architecture(cfg) or not weights:
                if depth < 4 and not architecture(cfg):
                    visit(d, depth + 1)
                continue
            quant = quant_metadata(cfg, read_json(d / "quantization_config.json"))
            meta = read_json(d / "tabbygui-source.json")
            fmt = quant.get("quant_method") or ("gguf" if all(f.suffix.lower() == ".gguf" for f in weights) else "safetensors")
            repo, revision = meta.get("repo"), meta.get("revision")
            if not repo and isinstance(meta.get("url"), str):
                try:
                    repo, _ = hub_target(meta["url"])
                except ValueError:
                    repo = None
            source, source_kind = "", ""
            if isinstance(repo, str) and REPO_ID.fullmatch(repo):
                ref = revision if isinstance(revision, str) else None
                label = meta.get("label")
                source = hub_url(repo, ref, label if isinstance(label, str) else None)
                source_kind = "Hub download"
            else:
                linked = shortcuts.get(d.name.casefold(), set())
                if len(linked) == 1:
                    source, source_kind = next(iter(linked)), "Hugging Face shortcut"
                    repo, _ = hub_target(source)
            base = meta.get("base_model") or card_upstream(d) or cfg.get("_name_or_path")
            result[d.relative_to(MODELS).as_posix()] = dict(
                format=fmt.upper(), bits=quant.get("bits"), source=source,
                source_kind=source_kind, revision=revision, ref=meta.get("ref"),
                repo=repo if source else None, base_model=base if isinstance(base, str) and REPO_ID.fullmatch(base) else None,
                architecture=architecture(cfg), native=text_config(cfg).get("max_position_embeddings"),
                size=sum(f.stat().st_size for f in assets))

    visit(MODELS, 1)
    return result

class GPUReading(NamedTuple):
    name: str
    total_mib: int
    used_mib: int
    utilization: int
    free_mib: int


def devices():
    raw = subprocess.check_output(["nvidia-smi", "--query-gpu=name,memory.total,memory.used,utilization.gpu,memory.free",
        "--format=csv,noheader,nounits"], creationflags=subprocess.CREATE_NO_WINDOW, timeout=6, text=True)
    return [GPUReading(name.strip(), int(total), int(used), int(util), int(free))
            for name,total,used,util,free in (line.rsplit(",",4) for line in raw.strip().splitlines())]

def preset(name):
    return api("/model/load_config", model_name=name)["settings"]

def save(name, settings):
    return api("/model/load_config/save", {"model_name":name, "settings":settings})

def active_model():
    # A regular API key lists resident models; an admin key scans the library.
    return next((m for m in api("/models",admin=False).get("data",[])
                 if m.get("max_model_len") or (m.get("meta") or {}).get("n_ctx")), {})

def load(name, settings):
    if library()[name]["format"] not in backend_formats():
        raise ValueError("This checkpoint needs an EXL backend that is unavailable in the current TabbyAPI build.")
    payload = {**settings, "model_name":name}
    validator = """
import json, sys
from endpoints.core.types.model import ModelLoadRequest, DraftModelLoadRequest
p = json.load(sys.stdin)
for model, data in ((ModelLoadRequest,p), (DraftModelLoadRequest,p.get('draft_model') or {})):
    extras = set(data) - model.model_fields.keys()
    if extras: sys.exit('Unknown load options: ' + ', '.join(sorted(extras)))
try:
    ModelLoadRequest.model_validate(p)
except ValueError as exc:
    sys.exit(str(exc))
"""
    check = subprocess.run([sys.executable,"-c",validator],cwd=ROOT,
        input=json.dumps(payload),capture_output=True,text=True,timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW)
    if check.returncode:
        raise ValueError(check.stderr.strip() or "The native load settings failed validation.")
    # Native cross-model switching waits for pending generations. Explicit
    # unload is needed only to reconfigure the model that is already resident.
    if active_model().get("id") == name:
        api("/model/unload", {})
    api("/model/load", payload)
    active = api("/model")
    if active.get("id") != name:
        raise ValueError(f"Server reports {active.get('id')} after loading {name}.")
    return name

def chat(name, vision=False, prompt="", options=None, image_path=None):
    from PIL import Image, ImageDraw
    import io, base64
    current=api("/model")
    if current.get("id") != name:
        raise ValueError("Load the selected model before running this test.")
    content = prompt or "What is 17 plus 6? Answer with the number only."
    if vision:
        if (current.get("parameters") or {}).get("use_vision") is False:
            raise ValueError("The active model was loaded without vision. Enable vision in its launch settings and reload.")
        if image_path:
            with Image.open(image_path) as img:
                mime=Image.MIME.get(img.format)
                if mime not in ("image/png","image/jpeg","image/webp"):
                    raise ValueError("Choose a PNG, JPEG or WebP image.")
                img.verify()
            payload=image_path.read_bytes()
        else:
            img = Image.new("RGB", (640,400), "white")
            ImageDraw.Draw(img).ellipse((100,65,360,325), fill="purple")
            buf = io.BytesIO()
            img.save(buf, "PNG")
            mime,payload="image/png",buf.getvalue()
        url=f"data:{mime};base64,"+base64.b64encode(payload).decode()
        content = [{"type":"image_url","image_url":{"url":url}},{"type":"text","text":prompt or ("Describe this image." if image_path else "Identify the color and shape.")}]
    r = api("/chat/completions", {"model":name,"messages":[{"role":"user","content":content}],"temperature":0,"max_tokens":256,**(options or {})})
    msg=r["choices"][0]["message"]
    usage=r["usage"]
    lines=[msg.get("content") or "(No answer text returned)"]
    if msg.get("reasoning_content"):lines+=["Reasoning returned by model",msg["reasoning_content"]]
    lines += [f"Input: {usage.get('prompt_tokens')} tokens    Output: {usage.get('completion_tokens')} tokens",
              f"Prompt processing: {usage.get('prompt_tokens_per_sec','—')} tokens/s    Generation: {usage.get('completion_tokens_per_sec','—')} tokens/s"]
    return "\n\n".join(lines)

REPO_ID = re.compile(r"[\w.-]+/[\w.-]+", re.ASCII)
EXL_BACKENDS = {"EXL3": "exllamav3", "EXL2": "exllamav2"}
MODEL_ASSETS = {
    "config.json", "quantization_config.json", "generation_config.json",
    "tokenizer_config.json", "tokenizer.json", "tokenizer.model", "tokenizer.tiktoken",
    "special_tokens_map.json", "added_tokens.json", "vocab.json", "vocab.txt", "merges.txt",
    "spiece.model", "sentencepiece.bpe.model", "chat_template.json", "chat_template.jinja",
    "processor_config.json", "preprocessor_config.json", "video_preprocessor_config.json",
    "image_processor_config.json", "feature_extractor_config.json", "vision_config.json",
    "model.safetensors.index.json", "readme.md", "license", "license.txt", "license.md",
}


def hub_target(query):
    query = query.strip()
    if query.startswith(("https://", "http://")):
        url = urlsplit(query)
        parts = url.path.strip("/").split("/")
        if url.scheme != "https" or url.netloc.lower() != "huggingface.co" or len(parts) < 2:
            raise ValueError("Use a Hugging Face model URL or enter a model name.")
        ref = unquote(parts[3]) if len(parts) > 3 and parts[2] in {"tree", "blob", "resolve"} else None
        return "/".join(parts[:2]), ref
    repo, marker, ref = query.strip("/").partition("@")
    if marker and REPO_ID.fullmatch(repo):
        return repo, ref or None
    return query.strip("/"), None


def hub_url(repo, revision=None, label=None):
    url = "https://huggingface.co/" + repo
    if revision:
        url += "/tree/" + quote(revision, safe="")
        if label and label != ".":
            url += "/" + quote(label, safe="/")
    return url


def architecture(cfg):
    values = cfg.get("architectures")
    if isinstance(values, list) and values and all(isinstance(value, str) for value in values):
        return values[0]
    return values if isinstance(values, str) else None


def text_config(cfg):
    text = cfg.get("text_config")
    return {**cfg, **text} if isinstance(text, dict) else cfg


def quant_metadata(cfg, standalone):
    embedded = text_config(cfg).get("quantization_config")
    embedded = embedded if isinstance(embedded, dict) else {}
    quant = {**embedded, **standalone}
    method = quant.get("quant_method")
    if isinstance(method, str):
        quant["quant_method"] = method.lower()
    else:
        quant.pop("quant_method", None)
    return quant


def backend_formats():
    return tuple(fmt for fmt, name in EXL_BACKENDS.items()
                 if (ROOT / "backends" / name / "model.py").is_file() and find_spec(name) is not None)


QUANT_TAGS = {"exl2","exl3","gguf","mlx","gptq","awq","bitsandbytes","fp4","fp8","nvfp4","mxfp4","quantized"}

def is_base_repository(info):
    slug=info.id.rsplit("/",1)[-1].lower()
    tags={tag.lower() for tag in info.tags or []}
    quant_name=r"(?:^|[-_. ])(?:exl[23]|gguf|mlx|gptq|awq|bnb|fp[48]|nvfp4|mxfp4|int[248]|[2-8]bit|\d+(?:\.\d+)?bpw)(?:$|[-_. ])"
    return not (QUANT_TAGS.intersection(tags) or re.search(quant_name,slug))

def catalog(query, fmt):
    raw = query.strip()
    query, ref = hub_target(raw)
    exact = None
    if REPO_ID.fullmatch(query):
        try:
            exact = HUB.model_info(query,timeout=12)
        except HfHubHTTPError as error:
            if error.response is None or error.response.status_code not in (401,404):
                raise
            if ref or raw.startswith("https://"):
                return []
        if exact and fmt == "Base":
            return [exact.id] if is_base_repository(exact) else []
        if exact and (ref or not is_base_repository(exact)):
            return [exact.id]
        query = query.rsplit("/",1)[-1]
    if fmt=="Base":
        return [m.id for m in HUB.list_models(search=query or None,filter="safetensors",sort="downloads",limit=100)
                if is_base_repository(m)][:50]
    formats = backend_formats()
    formats = formats if fmt == "All" else tuple(f for f in formats if f == fmt)
    if not formats:
        raise ValueError("No compatible ExLlama backend was found in this TabbyAPI installation.")
    names = {}
    for f in formats:
        tag = f.lower()
        format_marker = re.compile(r"(?:^|[-_. ])" + tag + r"(?:$|[-_. ])", re.I)
        searches = [{"search": query or None, "filter": tag}]
        if exact:
            searches.insert(0, {"filter": (f"base_model:quantized:{exact.id}", tag)})
        if query:
            searches.append({"search": f"{query}-{tag}" if tag not in query.lower() else query})
        else:
            searches.append({"search": tag})
        for filters in searches:
            for model in HUB.list_models(**filters, sort="downloads", limit=35):
                name = model.id
                slug = name.rsplit("/", 1)[-1]
                if re.search(r"(?:^|[-_. ])(?:gguf|mlx)(?:$|[-_. ])", slug, re.I):
                    continue
                if "filter" not in filters and not format_marker.search(slug):
                    continue
                names[name] = max(names.get(name, 0), model.downloads or 0)
    normalized_query = re.sub(r"[^a-z0-9]+", "", query.casefold())

    def relevance(name):
        normalized_name = re.sub(r"[^a-z0-9]+", "", name.rsplit("/", 1)[-1].casefold())
        return (normalized_name.startswith(normalized_query), normalized_query in normalized_name, names[name])

    return sorted(names, key=relevance, reverse=True)[:50] or ([exact.id] if exact else [])

def compatible_quants(repo):
    found={}
    for fmt in backend_formats():
        for model in HUB.list_models(filter=(f"base_model:quantized:{repo}",fmt.lower()),
                                     sort="downloads",limit=35):
            if not re.search(r"(?:^|[-_. ])(?:gguf|mlx)(?:$|[-_. ])",model.id.rsplit("/",1)[-1],re.I):
                found[model.id]=None
        for name in catalog(repo.rsplit("/",1)[-1],fmt):
            found[name]=None
    return list(found)[:50]

def hub_parent(info):
    declared = {tag.split(":", 2)[2] for tag in info.tags or ()
                if tag.startswith("base_model:quantized:") and REPO_ID.fullmatch(tag.split(":", 2)[2])}
    if len(declared) == 1:
        return next(iter(declared))
    if is_base_repository(info):
        return None
    base = getattr(getattr(info, "card_data", None), "base_model", None)
    if isinstance(base, list) and len(base) == 1:
        base = base[0]
    return base if isinstance(base, str) and REPO_ID.fullmatch(base) else None


def discover_hub_models(query, publish, stopped, *, exl3_only=False):
    """Emit model groups as the Hub returns rows, with an optional build to pin."""
    repo, ref = hub_target(query)
    if not repo and not exl3_only:
        return None
    if REPO_ID.fullmatch(repo):
        try:
            exact = HUB.model_info(repo, timeout=10)
        except HfHubHTTPError as error:
            if error.response is None or error.response.status_code not in (401, 404):
                raise
        else:
            parent = hub_parent(exact)
            direct = (exact.id, ref) if parent or not is_base_repository(exact) or ref else None
            if not exl3_only or "exl3" in {tag.casefold() for tag in exact.tags or ()}:
                publish(parent or exact.id, direct)
            elif not direct and not stopped():
                linked = HUB.list_models(filter=(f"base_model:quantized:{exact.id}", "exl3"),
                                         limit=1)
                if next(iter(linked), None) is not None:
                    publish(exact.id, None)
            return
    term = repo.rsplit("/", 1)[-1].replace(" ", "-")
    seen = set()
    for model in HUB.list_models(search=term or None, filter="exl3" if exl3_only else "safetensors",
                                 sort="downloads", limit=50):
        if stopped():
            return
        parent = hub_parent(model)
        group = parent or (model.id if exl3_only or is_base_repository(model) else None)
        if group and group.casefold() not in seen:
            seen.add(group.casefold())
            publish(group, None)


@lru_cache(maxsize=256)
def cached_hub_variants(repo, commit, ref, formats):
    return tuple(variants(repo, commit, formats, ref))


HUB_INSPECTION = ThreadPoolExecutor(max_workers=6, thread_name_prefix="hub-inspection")


def discover_hub_builds(model, direct, publish, stopped):
    """Inspect likely repos first, then stream builds from distinct additional revisions."""
    formats = tuple(fmt for fmt in backend_formats() if fmt=="EXL3")
    if not formats:
        return 0
    errors = 0
    additional = []

    def scan(repositories):
        nonlocal errors

        def first(repo, explicit, pinned):
            if stopped():
                return (), ()
            refs = HUB.list_repo_refs(repo)
            names = {entry.name: entry.target_commit for entry in (*refs.branches, *refs.tags)}
            label = pinned or ("main" if "main" in names else next(iter(names), "main"))
            commit = names.get(label, label)
            more = {commit}
            branches = []
            for ref, sha in names.items():
                if sha not in more:
                    more.add(sha)
                    branches.append((repo, sha, ref, explicit))
            try:
                rows = cached_hub_variants(repo, commit, label, formats)
            except (OSError, ValueError, requests.RequestException, HfHubHTTPError) as error:
                return (), branches, error
            return rows, branches

        pending = {HUB_INSPECTION.submit(first, repo, explicit, pinned): explicit
                   for repo, explicit, pinned in repositories if not stopped()}
        try:
            for future in as_completed(pending):
                if stopped():
                    return
                try:
                    rows, branches, *warnings = future.result()
                    errors += len(warnings)
                    additional.extend(branches)
                    for row in rows:
                        publish(row, pending[future])
                except (OSError, ValueError, requests.RequestException, HfHubHTTPError):
                    errors += 1
        finally:
            for future in pending:
                future.cancel()

    primary = {model: (True, None)}
    if direct:
        primary = {direct[0]: (direct[0] == model, direct[1]), **{
            key: args for key, args in primary.items() if key != direct[0]}}
    scan((repo, *flags) for repo, flags in primary.items())
    if stopped():
        return errors
    related = {}
    for fmt in formats:
        for info in HUB.list_models(filter=(f"base_model:quantized:{model}",fmt.lower()),
                                    sort="downloads",limit=20):
            related[info.id] = True
        if stopped():
            return errors
        slug = model.rsplit("/",1)[-1]
        for info in HUB.list_models(search=slug, filter=fmt.lower(),sort="downloads",limit=14):
            related.setdefault(info.id, False)
        if not related and not stopped():
            for info in HUB.list_models(search=slug,sort="downloads",limit=25):
                if re.search(r"(?:^|[-_. ])exl3(?:$|[-_. ])",info.id.rsplit("/",1)[-1],re.I):
                    related.setdefault(info.id,False)
    scan((repo, linked, None) for repo, linked in related.items() if repo not in primary)
    # Keep a short queue so typing a new query can stop obsolete work promptly.
    for offset in range(0,len(additional),6):
        if stopped():
            break
        batch=additional[offset:offset+6]
        pending = {HUB_INSPECTION.submit(cached_hub_variants, repo, sha, ref, formats): linked
                   for repo, sha, ref, linked in batch}
        try:
            for future in as_completed(pending):
                if stopped():
                    return errors
                try:
                    for row in future.result():
                        publish(row,pending[future])
                except (OSError, ValueError, requests.RequestException, HfHubHTTPError):
                    errors += 1
        finally:
            for future in pending:
                future.cancel()
    return errors


def checkpoint_files(files, parent):
    chosen = {}
    for base in dict.fromkeys([PurePosixPath("."), parent]):
        for name in files:
            path = PurePosixPath(name)
            if base not in path.parents:
                continue
            relative = path.relative_to(base)
            if (len(relative.parts) == 1 and (relative.name.lower() in MODEL_ASSETS or relative.suffix == ".jinja")
                or len(relative.parts) == 2 and relative.parts[0] == "additional_chat_templates"
                and relative.suffix == ".jinja"):
                chosen[relative.as_posix()] = name
    return chosen


def variants(repo, revision="main", formats=None, ref=None):
    if not REPO_ID.fullmatch(repo):
        raise ValueError("Invalid Hugging Face repository ID.")
    formats = backend_formats() if formats is None else formats
    info = HUB.model_info(repo, revision=revision, files_metadata=True, timeout=15)
    if not re.fullmatch(r"[0-9a-f]{40}", info.sha or ""):
        raise ValueError("Hugging Face did not supply an immutable commit ID.")
    files = {s.rfilename: s.size for s in info.siblings or []}
    groups = defaultdict(list)
    for name in files:
        path = PurePosixPath(name)
        if path.suffix.lower() == ".safetensors" and not path.name.startswith("adapter_"):
            groups[path.parent].append(name)

    loaded = {}

    def metadata(name, maximum):
        if not name or not isinstance(files[name], int) or not 0 < files[name] <= maximum:
            return {}
        if name not in loaded:
            # Inspect metadata in memory. Selection can work even when the
            # Windows Hub cache cannot create or replace files.
            url=hf_hub_url(repo,name,revision=info.sha,endpoint="https://huggingface.co")
            with requests.get(url,headers=build_hf_headers(),timeout=(5,12),stream=True) as response:
                response.raise_for_status()
                payload=bytearray()
                for chunk in response.iter_content(65536):
                    payload.extend(chunk)
                    if len(payload)>maximum:
                        raise ValueError(f"Metadata exceeds the inspection limit: {name}")
            data=json.loads(payload)
            loaded[name]=data if isinstance(data,dict) else {}
        return loaded[name]

    results = []
    for parent, weights in groups.items():
        assets = checkpoint_files(files, parent)
        cfg_name = assets.get("config.json")
        cfg = metadata(cfg_name, 4 * 2**20)
        quant_name = assets.get("quantization_config.json")
        if quant_name and PurePosixPath(quant_name).parent != parent:
            # Shared tokenizer/config assets may live at the root. Quant declarations
            # belong to their own checkpoint and cannot label another directory's weights.
            del assets["quantization_config.json"]
            quant_name = None
        declared = metadata(quant_name, 32 * 2**20)
        if cfg_name and PurePosixPath(cfg_name).parent != parent and not declared.get("quant_method"):
            continue
        quant = quant_metadata(cfg, declared)
        embedded_method = quant_metadata(cfg, {}).get("quant_method")
        format_code = quant.get("quant_method", "").upper()
        if not architecture(cfg) or format_code not in formats:
            continue
        if embedded_method and embedded_method.upper() != format_code:
            continue
        if "tokenizer.json" not in assets and (format_code == "EXL3" or "tokenizer.model" not in assets):
            continue
        alternative_templates = [name for name in assets
                                 if "/" not in name and name.endswith(".jinja") and name != "chat_template.jinja"]
        template = None
        if "chat_template.jinja" not in assets and len(alternative_templates) == 1:
            tokenizer = metadata(assets.get("tokenizer_config.json"), 16 * 2**20)
            if not tokenizer.get("chat_template"):
                template = alternative_templates[0]
                assets["chat_template.jinja"] = assets.pop(template)

        index_name = assets.get("model.safetensors.index.json")
        weight_names = {PurePosixPath(name).name for name in weights}
        if index_name and PurePosixPath(index_name).parent != parent:
            del assets["model.safetensors.index.json"]
        elif index_name:
            weight_map = metadata(index_name, 32 * 2**20).get("weight_map")
            if (not isinstance(weight_map, dict) or not weight_map
                or any(not isinstance(name, str) or name not in weight_names for name in weight_map.values())):
                continue
        if not complete_shards(weight_names):
            continue

        assets.update({PurePosixPath(name).name: name for name in weights})
        sizes = {name: files[name] for name in assets.values()}
        if any(not isinstance(size, int) or size < 0 for size in sizes.values()) or any(not sizes[name] for name in weights):
            continue
        bits = quant.get("bits")
        if not isinstance(bits, (int, float)) or not 0 < bits < 32:
            hint = re.search(r"(\d+(?:\.\d+)?)\s*bpw\b", f"{ref or revision} {parent} {repo}", re.I)
            bits = float(hint[1]) if hint else None
        results.append(dict(
            repo=repo, ref=ref or revision, revision=info.sha, format=format_code,
            label=parent.as_posix(), files=list(assets.values()), targets=assets, sizes=sizes,
            bytes=sum(sizes.values()), weight_bytes=sum(sizes[name] for name in weights),
            bits=bits, architecture=architecture(cfg), native=text_config(cfg).get("max_position_embeddings"),
            vision=isinstance(cfg.get("vision_config"), dict), kv_bytes_per_token=kv_bytes_per_token(cfg),
            base_model=model_base(info, cfg), template_fallback=template))
    return results


def complete_shards(names):
    groups = defaultdict(set)
    for name in names:
        match = re.fullmatch(r"(.+)-(\d+)-of-(\d+)\.safetensors", name)
        if match:
            groups[(match[1], int(match[3]))].add(int(match[2]))
    return all(total == len(parts) and min(parts) == 1 and max(parts) == total
               for (_, total), parts in groups.items())


def model_base(info, cfg):
    card = getattr(info, "card_data", None)
    base = getattr(card, "base_model", None) or cfg.get("_name_or_path")
    if isinstance(base, list) and len(base) == 1:
        base = base[0]
    return base if isinstance(base, str) and REPO_ID.fullmatch(base) else None


def kv_bytes_per_token(cfg):
    text = text_config(cfg)
    layers = text.get("num_hidden_layers")
    heads = text.get("num_attention_heads")
    kv_heads = text.get("num_key_value_heads", heads)
    head_dim = text.get("head_dim")
    if head_dim is None and isinstance(heads, int) and heads > 0:
        hidden = text.get("hidden_size")
        head_dim = hidden // heads if isinstance(hidden, int) else None
    fields = (layers, kv_heads, head_dim)
    if all(isinstance(n, int) and n > 0 for n in fields):
        # Two bytes each for the key and value at FP16.
        return 4 * layers * kv_heads * head_dim
    return None


def inspect_revisions(repo, selected="All revisions", fmt="All"):
    formats = backend_formats()
    if fmt != "All":
        formats = tuple(f for f in formats if fmt == f)
    if not formats:
        return [], [], []
    refs = HUB.list_repo_refs(repo)
    revisions = {branch.name: branch.target_commit for branch in [*refs.branches, *refs.tags]}
    names = sorted(revisions, key=lambda name: (name != "main", name.casefold()))
    if selected != "All revisions":
        return variants(repo, revisions.get(selected, selected), formats, selected), names, []

    checks = {}
    for name in names or ["main"]:
        checks.setdefault(revisions.get(name, name), name)
    results, failed = [], []
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {rev: pool.submit(variants, repo, rev, formats, name) for rev, name in checks.items()}
        for rev, future in jobs.items():
            try:
                results.extend(future.result())
            except (HfHubHTTPError, OSError, ValueError, requests.RequestException) as error:
                failed.append((checks[rev], str(error)))
    if failed and len(failed) == len(jobs):
        raise ValueError(f"Could not inspect Hugging Face revisions. {failed[0][0]}: {failed[0][1]}")
    return results, names, failed


VRAM_RESERVE_BYTES = 3 * 2**30
CACHE_MODES = ("FP16", *(f"{bits},{bits}" for bits in (4,6,8,2,3,5,7)),
               *(f"{key},{value}" for key in range(2,9) for value in range(2,9) if key!=value))


def vram_estimate(variant, gpus, context, cache_mode="FP16"):
    weights=variant.get("weight_bytes")
    per_token=variant.get("kv_bytes_per_token")
    if not weights or not per_token:
        return None,None
    # Scale the FP16 KV estimate by nominal key/value precision. Runtime
    # allocations and quantization metadata are outside this estimate.
    bits=32 if cache_mode=="FP16" else sum(map(int,cache_mode.split(",")))
    used=weights+(per_token*context*bits+31)//32
    capacity=max((gpu.total_mib for gpu in gpus),default=0)*2**20
    return used,capacity-used if capacity else None


def recommendation(choices, gpus, context=4096, cache_mode="FP16"):
    installed = backend_formats()
    fit = []
    for variant in choices:
        used,headroom = vram_estimate(variant,gpus,context,cache_mode)
        native = variant["native"]
        architecture_eligible = known_architecture(variant["format"], variant["architecture"])
        if (variant["format"] in installed and variant["bits"] and architecture_eligible
            and (not isinstance(native, int) or native >= context)
            and headroom is not None and headroom>=VRAM_RESERVE_BYTES):
            fit.append((variant,used+VRAM_RESERVE_BYTES))
    return max(fit, key=lambda item: (item[0]["bits"], -item[1]), default=(None, None))


@lru_cache(maxsize=256)
def known_architecture(fmt, name):
    # Read package metadata without importing Torch or initializing CUDA.
    package = find_spec(EXL_BACKENDS[fmt])
    if not package or not package.submodule_search_locations or not name:
        return False
    root = Path(next(iter(package.submodule_search_locations)))
    paths = (root / "architecture").glob("*.py") if fmt == "EXL3" else (root / "architecture.py",)
    pattern = re.compile(r"\barch_string\s*=\s*['\"]" + re.escape(name) + r"['\"]")
    return any(pattern.search(path.read_text(encoding="utf-8", errors="replace"))
               for path in paths if path.is_file())


@contextmanager
def download_lock(stage):
    stage.parent.mkdir(parents=True, exist_ok=True)
    with (stage.parent / (stage.name + ".lock")).open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError("This checkpoint is already downloading.") from error
        yield


def install(v, notify):
    import hashlib

    repo, revision, label = v["repo"], v["revision"], v["label"]
    if v["format"] not in backend_formats() or not REPO_ID.fullmatch(repo):
        raise ValueError("Select an EXL checkpoint supported by this TabbyAPI installation.")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("The download must point to an immutable Hugging Face commit.")
    signature = hashlib.sha256(f"{repo}\n{revision}\n{label}".encode()).hexdigest()[:12]
    name = repo.split("/")[-1]
    description = v["ref"] if v["ref"] != "main" else label if label != "." else ""
    description = re.sub(r"[^-\w.]+", "-", description, flags=re.ASCII).strip(".-")[:32]
    display_name = f"{name[:66]}-{description}" if description else name[:66]
    dest = MODELS / f"{display_name}-{signature}"
    stage = MODELS / ".tabbygui-downloads" / signature
    target_names = set()
    for target, source in v["targets"].items():
        for name in (target, source):
            path = PurePosixPath(name)
            if (path.is_absolute() or name != path.as_posix() or not path.parts
                or any(part == ".." or PureWindowsPath(part).is_reserved() or part.endswith((" ", "."))
                       or re.search(r'[<>:"\\|?*\x00-\x1f]', part)
                       for part in path.parts)):
                raise ValueError("Invalid repository file path.")
        if target.casefold() in target_names:
            raise ValueError(f"Duplicate filename for Windows: {target}")
        target_names.add(target.casefold())
    with download_lock(stage):
        if dest.exists():
            raise ValueError(f"Already installed at {dest}")
        return install_checkpoint(v, dest, stage, notify)


def install_checkpoint(v, dest, stage, notify):
    import tempfile

    stage.mkdir(parents=True, exist_ok=True)
    pending = sum(size for name, size in v["sizes"].items()
                  if not (stage / name).is_file() or (stage / name).stat().st_size != size)
    if shutil.disk_usage(stage).free < pending:
        raise ValueError("Insufficient free disk space for the remaining model files.")

    # Keep completed downloads available for retry. TabbyAPI only sees a complete checkpoint.
    with tempfile.TemporaryDirectory(dir=stage, prefix="ready-") as temporary:
        ready = Path(temporary)
        for i, (target, source) in enumerate(v["targets"].items(), start=1):
            notify(f"Downloading {i}/{len(v['targets'])}   {source}")
            local = Path(hf_hub_download(v["repo"], source, revision=v["revision"], local_dir=stage))
            if local.stat().st_size != v["sizes"][source]:
                raise ValueError(f"Unexpected size for {source}. Retry the download.")
            output = ready / target
            output.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(local, output)
            except OSError:
                shutil.copy2(local, output)
        provenance = {k: v[k] for k in ("repo", "revision", "ref", "label", "format", "bits", "base_model")}
        provenance["url"] = hub_url(v["repo"], v["revision"], v["label"])
        (ready / "tabbygui-source.json").write_text(json.dumps(provenance, indent=2), encoding="utf-8")
        ready.rename(dest)
    shutil.rmtree(stage, ignore_errors=True)
    return dest.name
