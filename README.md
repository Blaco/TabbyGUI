# TabbyGUI

<p align="center">
  <strong>A Windows desktop control room for TabbyAPI</strong><br>
  Browse EXL3 checkpoints, configure model launches, watch GPU memory, and keep useful settings with each model.
</p>

<p align="center">
  <a href="https://github.com/Blaco/TabbyGUI/releases"><img src="https://img.shields.io/github/v/release/Blaco/TabbyGUI?label=release" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"></a>
  <a href="https://github.com/theroyallab/TabbyAPI"><img src="https://img.shields.io/badge/backend-TabbyAPI-orange" alt="TabbyAPI backend"></a>
</p>

<p align="center">
  <img src="assets/tabbygui-overview.png" alt="TabbyGUI model library with model loading controls, GPU status, sampling settings, and launch parameters" width="960">
</p>

<p align="center"><sub>Illustrative screenshot. Hardware readings and model details are sample values.</sub></p>

TabbyGUI is a companion app for [TabbyAPI](https://github.com/theroyallab/TabbyAPI), with a Windows tray controller and desktop interface for its local model server. It focuses on TabbyAPI's EXL loader workflow and presents supported launch settings as direct controls, with the generated YAML visible for review.

## What it does

- Finds a local TabbyAPI installation and starts or stops its server.
- Lists local checkpoints and edits the loader settings used to load them.
- Searches Hugging Face for models and compatible EXL3 builds, then downloads a selected checkpoint.
- Estimates VRAM use and headroom for a selected build, context length, and cache mode.
- Runs text and image requests for diagnostics and bounded auto-configuration checks.
- Compares published model benchmark data and offers an optional external agent workflow for deeper configuration review.
- Remembers desktop preferences, model-specific generation settings, table views, and named launch presets.

## Requirements

- Windows 10 or 11, Windows PowerShell 5.1, and Windows Script Host.
- A separately installed, working [TabbyAPI](https://github.com/theroyallab/TabbyAPI) checkout. TabbyGUI asks you to select its folder; it does not bundle or install TabbyAPI.
- The Python environment used by that TabbyAPI installation, including its installed GUI/runtime dependencies. TabbyGUI launches the Python interpreter from TabbyAPI's `venv` or `.venv`.
- An NVIDIA GPU and `nvidia-smi` for GPU monitoring and automatic VRAM-aware configuration. Other hardware may still run TabbyAPI where its upstream backend supports it, but TabbyGUI's VRAM-aware features depend on NVIDIA telemetry.
- Internet access for Hugging Face searches/downloads, online benchmark data, and any external agent CLI you choose.

TabbyGUI targets the controls and model formats supported by the installed TabbyAPI version. For backend installation, supported model formats, loader behavior, and upstream changes, use the [TabbyAPI repository and documentation](https://github.com/theroyallab/TabbyAPI).

## Install and first launch

1. Download and extract a [TabbyGUI release](https://github.com/Blaco/TabbyGUI/releases) into a writable folder.
2. Run `Launch-TabbyGUI.vbs` or `Launch-TabbyTray.vbs`. On first use, select the TabbyAPI folder containing `main.py` and `config.yml`. The app cannot continue until it has a valid backend location.
3. In TabbyGUI, open **Diagnostics** and choose **Start server** to start TabbyAPI without loading a model. Use the tray's **Start TabbyAPI** when you want TabbyAPI's configured startup model.
4. Open **Model library**, select a checkpoint, review its launch settings, then click **Load model**.

The API port is read from TabbyAPI's `config.yml` (`network.port`, normally 5000). API keys are read from that installation's `api_tokens.yml`. Keep the API bound to a trusted local interface and protect those files as you would other local service credentials.

## The tabs

### Model library

Manage checkpoints already present in the configured model folders. The model selector shows local models, their detected loader format, and recorded Hugging Face source information when available.

The main controls cover context and cache sizes, cache precision, chunk size, batch size, GPU reserve, vision and vision offload, reasoning parsing, template thinking, thinking effort, temperature, top-p, and min-p. Controls are disabled or marked unavailable when the selected model does not expose a known capability. **Advanced controls** presents additional TabbyAPI loader options; the YAML editor remains available so you can inspect and adjust the final launch configuration.

- **Load model** sends the current YAML configuration to TabbyAPI.
- **Save model defaults** writes settings for the selected model in its native model configuration.
- **Named presets** keep alternate launch configurations that you can apply and review.
- Thinking and sampling choices are remembered per model and applied on later loads. Sampling **Force** options decide whether TabbyAPI request values may override the model's saved sampling values.
- The header shows current GPU memory readings when NVIDIA telemetry is available.

**Auto configure** applies a selected profile, checks the model's capabilities, chooses a starting launch configuration, and can run bounded text and vision checks where supported. **Safe**, **Balanced**, and **Maximum context** trade context size against measured free-VRAM floors. These are starting points based on the current machine and TabbyAPI behavior, not a guarantee for every workload: longer prompts, images, concurrent applications, and generation-time allocations can consume more memory.

**Optimize with agent** opens the selected agent CLI with a model-configuration task. See [Agent-assisted optimization](#agent-assisted-optimization) for setup and data handling.

### Hugging Face

Search by model name, repository, or URL. Search results arrive as they are found. The **EXL3 builds** option narrows results to repositories identified as EXL3 checkpoints. Expand a model to view its builds, repository revision, quantization details, disk size, and native context where available.

Select a build to see estimated VRAM use and remaining headroom for the current recommendation context and cache mode. Estimates update as those controls change and follow the highlighted build, even when it is not the recommended quant. The estimate is a planning aid; a real load and inference test is the useful check for a specific machine.

Choose a repository revision to inspect it, then select a build and download it to the configured model location. TabbyGUI records the source repository and immutable revision for downloaded checkpoints when available. Use **View benchmarks** to look for matching public leaderboard entries. A missing entry means the benchmark source did not provide a match; it does not mean the model has no capabilities.

### Benchmarks

Compare local models, a selected model, or online rankings from the supported public leaderboard sources: the [UGI Leaderboard](https://huggingface.co/spaces/DontPlanToEnd/UGI-Leaderboard) and [EQ-Bench](https://eqbench.com). The table presents available category scores and model metadata, including parameter count, UGI, willingness, political-lean, repetition, writing, release date, and model type when those sources provide the fields.

Use the live lookup box to narrow visible rows. Click column headings to sort, drag headings to reorder, and use **Filters** to show or hide columns. TabbyGUI remembers the selected ranking view, leaderboard, column visibility, order, widths, and lookup text. **Reset view** restores default columns and sorting while retaining the selected leaderboard and ranking view.

Leaderboard labels and scores are copied from their upstream sources and may change as those projects update. A blank cell means that a score was not available for that model in the chosen source. Published scores are not measurements of your local quant or hardware.

### Diagnostics

Start or stop the TabbyAPI server, run a text request, or test an image with the loaded model. The vision test requires a vision-capable model loaded with vision enabled. Choose a local image or use the built-in test image.

Diagnostic request controls include a prompt, optional assistant/thought prefix, template-thinking override, and reasoning budget. These values apply to that diagnostic request; they do not rewrite the model's saved launch settings. Replies, timing information, optimization reports, and errors appear in the diagnostic output area. **Open API interface** opens TabbyAPI's local web UI.

### Console

View the TabbyAPI process output and errors without keeping a separate terminal open. The console follows new output automatically, supports selecting and copying text, and recognizes common local links such as IP addresses and URLs when they appear in the output. Use it when a server start, model load, or diagnostic request needs more detail.

### Settings

Edit the TabbyAPI configuration locations exposed by the app, including model and related data directories and startup model choices. The startup-model controls are populated from models found under the configured model location. Changes are written to the selected TabbyAPI installation's `config.yml`; restart the server to apply server-level changes.

The idle-unload reminder is a local reminder shown after a configurable period without server log activity while TabbyGUI is open. It does not silently unload a model. Window placement, settings drafts, and other desktop view preferences are stored locally under `%LOCALAPPDATA%\TabbyGUI`.

## Agent-assisted optimization

The **Optimize with agent** action can launch Codex, Claude Code, Gemini CLI, OpenCode, or a custom command configured by the user. The selected CLI must already be installed and authenticated. TabbyGUI does not bundle an agent, provide its account, or pay its service charges.

The agent receives a task containing the selected model name and local TabbyAPI/model paths so it can inspect and propose or run configuration work. What the agent can read or change depends on the CLI, its permissions, and the user's choices. If that CLI sends prompts or tool results to an external service, the provider's privacy terms and billing apply. Review its requested actions and keep credentials out of custom arguments. Custom command settings are stored locally in plain text.

## Files and data

- The selected TabbyAPI folder contains the backend's own configuration, API tokens, and model configuration files.
- `%LOCALAPPDATA%\TabbyGUI` stores desktop preferences, remembered views, Hub search state, and local benchmark caches.
- The application folder stores named presets and tray logs.
- Hugging Face searches and downloads contact Hugging Face. Online benchmark views retrieve public data from their upstream projects.
- The optional agent workflow can expose model names and local paths to the selected agent as described above.

TabbyGUI does not upload model weights to its own service. Check the selected agent provider and the upstream services you use for their own data handling.

## Licensing and upstream projects

TabbyGUI is licensed under the [MIT License](LICENSE). That license applies to this project; it does not relicense TabbyAPI or the packages installed in its Python environment.

[TabbyAPI](https://github.com/theroyallab/TabbyAPI) is a separate project published under the [GNU Affero General Public License v3.0](https://github.com/theroyallab/TabbyAPI/blob/main/LICENSE). Install and use it according to its own license and notices. Python packages, model weights, Hugging Face repositories, benchmark datasets, and agent tools can each have separate terms. Check the relevant upstream license and model card before downloading, modifying, or redistributing them.

This repository does not bundle TabbyAPI, model weights, or the external agent tools. The project license covers TabbyGUI's files; upstream projects and model content remain under their respective terms.

## Troubleshooting

- **TabbyAPI folder prompt:** select the folder that directly contains `main.py` and `config.yml`; ensure it has a usable `venv` or `.venv`.
- **Server does not start:** check the **Console** tab and the TabbyAPI installation's own requirements and configuration.
- **No GPU telemetry or VRAM estimates:** install a working NVIDIA driver with `nvidia-smi` available on `PATH`.
- **A checkpoint is missing from Hugging Face results:** try its exact repository ID or URL, inspect the repository/revision, or turn off **EXL3 builds**. Search indexing cannot identify every compatible checkpoint.
- **Load fails despite a favorable estimate:** reduce context or cache size and retry. The estimate cannot account for every other GPU process or all model-specific allocations.
- **Vision test fails:** confirm the model supports vision, enable it in the model's launch settings, and reload the model before testing.

---

<p align="center">
  <strong>TabbyGUI</strong> · A companion interface for <a href="https://github.com/theroyallab/TabbyAPI">TabbyAPI</a><br>
  <sub>Released under the MIT License · Backend and model licenses remain separate</sub>
</p>
