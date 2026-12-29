"""Measured local preset optimization through TabbyAPI's normal load API."""
import platform
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import engine as e


PROFILES = ("Safe", "Balanced", "Maximum context")
CONTEXT_STEPS = (262144, 196608, 131072, 98304, 65536, 49152, 32768, 16384, 8192, 4096, 2048)


def context_candidates(native, baseline, profile):
    limit = native if isinstance(native, int) and native > 0 else baseline
    if profile == "Safe":
        target = min(limit, max(8192, min(baseline, 32768)))
    elif profile == "Maximum context":
        target = limit
    else:
        target = min(limit, max(baseline, 65536))
    target = target // 256 * 256
    values = {target}
    values.update(step for step in CONTEXT_STEPS if step <= target and step <= limit)
    return sorted((value for value in values if value >= 256), reverse=True)


def optimize(name, progress, source="Hardware", profile="Balanced"):
    if profile not in PROFILES:
        raise ValueError("Choose Safe, Balanced, or Maximum context.")
    gpus = e.devices()
    if not gpus:
        raise ValueError("NVIDIA VRAM telemetry is required to verify headroom.")
    previous = e.active_model().get("id")
    previous_settings = e.preset(previous) if previous else None
    original = e.preset(name)
    meta = e.library()[name]
    if meta["format"] not in e.backend_formats():
        raise ValueError("This checkpoint's backend is unavailable in TabbyAPI.")
    folder = e.MODELS / name
    preset_path = folder / "tabby_config.yml"
    def preset_bytes():
        try:
            return preset_path.read_bytes()
        except FileNotFoundError:
            return None
    snapshot = preset_bytes()
    caps = e.capabilities(folder)
    vision = bool(caps["vision"])
    try: baseline = int(original.get("max_seq_len") or 32768)
    except (TypeError, ValueError): baseline = 32768
    if baseline < 256:
        baseline = 32768
    native = meta["native"] or baseline
    reserve_values = original.get("autosplit_reserve")
    if not isinstance(reserve_values, list): reserve_values = [reserve_values or 0]
    floor = 3072 if profile == "Safe" else 2560
    load_reserve = 4096 if profile == "Safe" else 3072
    reserve = [max(load_reserve, int(value or 0)) for value in reserve_values] or [load_reserve]
    if len(reserve) < len(gpus):
        reserve.extend([reserve[-1]] * (len(gpus) - len(reserve)))
    cache_mode = original.get("cache_mode") if original.get("cache_mode") in e.CACHE_MODES else "4,4"
    progress(f"{gpus[0].name} · {gpus[0].total_mib/1024:.0f} GiB VRAM · {e.psutil.virtual_memory().total/2**30:.0f} GiB RAM")
    ram = e.psutil.virtual_memory()
    report = [f"Profile: {profile} · {gpus[0].name} · {platform.processor()} · {ram.total/2**30:.0f} GiB RAM",
              f"Load reserve: {', '.join(f'{value:,}' for value in reserve)} MiB per GPU · measured floor: {floor:,} MiB"]
    candidates = context_candidates(native, baseline, profile)
    estimate_input = {"weight_bytes":meta["size"],
                      "kv_bytes_per_token":e.kv_bytes_per_token(e.read_json(folder/"config.json"))}

    def verify(n):
        free = []
        def sample():
            current = e.devices()
            if len(current) != len(gpus):
                raise ValueError("GPU telemetry changed during setup.")
            free.append(min(gpu.free_mib for gpu in current))
        sample()
        if free[-1]<floor:
            raise ValueError(f"Only {free[-1]:,} MiB free after loading; need {floor:,} MiB.")
        done = threading.Event()
        def monitor():
            while not done.is_set():
                try:
                    sample()
                except Exception:
                    pass
                done.wait(.35)
        worker = threading.Thread(target=monitor,daemon=True)
        worker.start()
        try:
            # Bound prompt length so default setup checks KV use without
            # attempting hundreds of thousands of input tokens.
            probe_tokens = min(max(n - 2048, 0), 32768)
            filler = " An oak grows beside a road." * (probe_tokens//10)
            options = {"enable_thinking":False} if caps["thinking"] else {}
            answer = e.chat(name,False,filler+"\nWhat is 17 plus 6? Answer with the number only.",options)
            result_text = answer.split("\n\nInput:",1)[0].split("\n\nReasoning returned",1)[0]
            if not re.search(r"\b23\b",result_text):
                raise ValueError("The text check did not return the expected answer.")
            image_answer = e.chat(name,True,"Identify the color and shape in the image.",options) if vision else ""
            if vision and not all(word in image_answer.lower() for word in ("purple","circle")):
                raise ValueError("The image check did not identify the purple circle.")
        finally:
            done.set()
            worker.join(8)
        sample()
        lowest = min(free)
        if lowest<floor:
            raise ValueError(f"Only {lowest:,} MiB of sampled free VRAM; need {floor:,} MiB.")
        match = re.search(r"Input: ([\d,]+) tokens", answer)
        tested_tokens = int(match.group(1).replace(",", "")) if match else None
        return lowest,"\n\n".join(filter(None,(answer,image_answer))),tested_tokens

    def restore_server():
        if previous:
            e.load(previous,previous_settings)
        elif e.active_model():
            e.api("/model/unload",{})

    def restore_preset():
        if snapshot is None:
            preset_path.unlink(missing_ok=True)
            return
        with tempfile.NamedTemporaryFile(dir=folder,delete=False) as stream:
            temp = Path(stream.name)
            stream.write(snapshot)
        try:
            temp.replace(preset_path)
        finally:
            temp.unlink(missing_ok=True)

    changed_server = saved = False
    try:
        if not candidates:
            raise ValueError("No supported starting context was found.")
        if previous:
            changed_server = True
            e.api("/model/unload",{})
        idle_gpus = e.devices()
        if len(idle_gpus)!=len(gpus) or max(gpu.free_mib for gpu in idle_gpus)<load_reserve:
            raise ValueError("Free GPU memory before running auto configure.")
        report.append("NVIDIA-reported free VRAM before load: "+", ".join(f"{gpu.free_mib:,} MiB" for gpu in idle_gpus))
        if snapshot is None and len(idle_gpus)==1:
            # Use nominal KV size to pick a first attempt. Always leave some
            # attempts available when model metadata overestimates allocation.
            gpu = idle_gpus[0]
            def fits(n, mode):
                used,_ = e.vram_estimate(estimate_input,idle_gpus,n,mode)
                return used is None or used <= (gpu.free_mib-reserve[0])*2**20
            fitting = [n for n in candidates if fits(n,"4,4")]
            if fitting:
                # Maximum context also probes the next size above the estimate.
                first = fitting[0]
                higher = [n for n in candidates if n>first]
                candidates = (higher[-1:] if profile == "Maximum context" else []) + fitting
            if profile != "Maximum context" and estimate_input["kv_bytes_per_token"] and fits(candidates[0],"8,8"):
                cache_mode = "8,8"
        if len(candidates)>7:
            candidates=candidates[:4]+candidates[-3:]
        for n in candidates:
            modes = (cache_mode,"4,4") if cache_mode!="4,4" else (cache_mode,)
            for mode in modes:
                try:
                    changed_server = True
                    settings, lowest, answer, tested_tokens = attempt(n,mode,original,vision,reserve,profile,verify,name,progress)
                except ValueError as err:
                    detail = str(err).splitlines()
                    report.append(f"{n:,} tokens · {mode} KV — {detail[0] if detail else 'Check failed'}")
                    continue
                if preset_bytes()!=snapshot:
                    raise ValueError("The preset was edited during setup. Run auto configure again to use the new settings.")
                saved = True
                e.save(name,settings)
                e.load(name,e.preset(name))
                record = e.active_model()
                if (record.get("max_model_len") or (record.get("meta") or {}).get("n_ctx")) != n:
                    raise ValueError("Reload reported a different context size.")
                if min(gpu.free_mib for gpu in e.devices())<floor:
                    raise ValueError("The saved preset did not leave enough free VRAM on reload.")
                used,_ = e.vram_estimate(estimate_input,idle_gpus,n,mode)
                if used is not None and len(idle_gpus)==1:
                    observed = (idle_gpus[0].free_mib-lowest)/1024
                    report.append(f"Model and KV estimate: {used/2**30:.2f} GiB · largest sampled drop in free VRAM: {observed:.2f} GiB.")
                try:
                    e.record_optimization(name,source,{"context":n,"cache_mode":mode,
                        "minimum_free_vram_mib":lowest,"tested_prompt_tokens":tested_tokens,
                        "vision_tested":vision,"text_tested":True,"profile":profile,
                        "checked_at":datetime.now(timezone.utc).isoformat(),
                        "gpu_snapshot":[gpu._asdict() for gpu in idle_gpus],
                        "free_vram_source":"nvidia-smi memory.free",
                        "cpu":platform.processor(),"system_ram_bytes":ram.total,
                        "estimated_model_and_cache_bytes":used})
                except OSError as err:
                    report.append(f"Preset saved. The optimization badge could not be recorded: {err}")
                tested=f"The text probe used {tested_tokens:,} input tokens." if tested_tokens else "Generation check completed."
                tested+=" Vision ran as a separate request." if vision else ""
                tested+=" Longer prompts and different workloads can leave less free VRAM."
                return "\n\n".join([*report,f"Saved and reloaded {n:,} tokens with {mode} KV. NVIDIA reported a sampled minimum of {lowest:,} MiB free. {tested}",answer])
        raise ValueError("No candidate passed the checks.\n"+"\n".join(report))
    except Exception as err:
        recovery = []
        for needed, restore in ((saved,restore_preset),(changed_server,restore_server)):
            if needed:
                try:
                    restore()
                except Exception as failure:
                    recovery.append(str(failure))
        if recovery:
            raise ValueError(f"{err}\nRecovery incomplete: {'; '.join(recovery)}") from err
        if previous and changed_server:
            raise ValueError(f"{err}\nRestored {previous} from saved settings. Reload from the editor to reapply temporary overrides.") from err
        raise


def attempt(n, cache_mode, original, vision, reserve, profile, verify, name, progress):
    settings = {**original,"max_seq_len":n,"cache_size":n,"cache_mode":cache_mode,
                "chunk_size":original.get("chunk_size") or 256,
                "max_batch_size":original.get("max_batch_size") or 1,"autosplit_reserve":reserve}
    if vision:
        settings.update(vision=True,vision_offload=original.get("vision_offload",True))
    progress(f"Testing {n:,} tokens · {profile} · {cache_mode} KV · {'text and vision' if vision else 'text'}")
    e.load(name,settings)
    return settings,*verify(n)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Measure and save a local TabbyAPI preset.")
    parser.add_argument("--model", required=True, choices=tuple(e.library()))
    parser.add_argument("--source",choices=("Codex","Agent","Hardware"),default="Hardware")
    parser.add_argument("--profile",choices=PROFILES,default="Balanced")
    args = parser.parse_args()
    print(optimize(args.model, lambda message: print(message, flush=True),args.source,args.profile))
