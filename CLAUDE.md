# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Daobidao is a cross-platform desktop voice input tool (Linux + macOS): hold a hotkey, speak, release to have speech transcribed and typed into the focused window. Uses Qwen3-ASR (Alibaba Qwen team's encoder-decoder ASR) ONNX int8 quantization for local STT, loaded via Microsoft's `onnxruntime` (no PyTorch, no transformers), and clipboard-based paste for text input.

Project uses **src layout**: all Python code lives under `src/daobidao/` as a single installable distribution. `uv sync` installs it as an editable wheel; the `daobidao` console script (or `python -m daobidao`) is the only entry point. Dev setup scripts live in `scripts/`.

**Distribution is PyPI only, installed via `uv tool install daobidao`**. We don't document or support pipx / bare `pip install` paths — the in-app auto-updater only recognizes uv tool installs and shows a "please upgrade via uv tool" hint otherwise. No `.app` bundle as a release artifact, no `.deb`, no `python-build-standalone` bootstrap. If you see anything about `packaging/` / `scripts/build.sh` / `setup_window.py` in old docs, those were deleted in round 14 (see `docs/14-PyPI分发/`).

**Round 26 replaced SenseVoice with Qwen3-ASR**. SenseVoice recognized only keywords on many real utterances; Qwen3-ASR-0.6B produces exact-text matches on the same audio. Migration details in `docs/26-Qwen3-ASR替换SenseVoice/`. If you see anything about `stt/sense_voice.py` / `_wav_frontend.py` / `kaldi-native-fbank` / `sentencepiece` in old docs, those are gone — the STT stack is now `onnxruntime + tokenizers + modelscope + numpy`.

**Future work / backlog** is tracked in **GitHub Issues** ([open issues](https://github.com/pkulijing/daobidao/issues)). Each issue carries three labels: `type:*` / `area:*` / `priority:*` (P0 必须做、P1 重大新功能、P2 一般小功能小修复). There is **no local index file** — the issue is the single source of truth, and the at-a-glance view is the [open-items saved query](https://github.com/pkulijing/daobidao/issues?q=is%3Aissue+is%3Aopen+label%3Apriority%3AP0%2Cpriority%3AP1%2Cpriority%3AP2) (`/triage` ranks them by priority × scope when picking the next round). Items we **deliberately decided not to do** are archived as closed issues labelled [`wontfix`](https://github.com/pkulijing/daobidao/issues?q=is%3Aissue+is%3Aclosed+label%3Awontfix) so a future reader hitting them in an old SUMMARY doesn't mistake them for oversights. New ideas during a round go straight to `gh issue create` (templates in `.github/ISSUE_TEMPLATE/`); per-round `SUMMARY.md` "后续 TODO" sections should reference an issue # rather than re-describing the idea inline.

Platform-specific backends in `src/daobidao/backends/`:

- **Linux**: evdev for keyboard events, xclip+xdotool for text input, XDG autostart
- **macOS**: pynput for keyboard events and text input, LaunchAgents for autostart

## Commands

```bash
# Dev env setup (contributor clones repo; handles portaudio, uv, input group on Linux)
bash scripts/setup.sh          # auto-detects macOS / Linux
# manual equivalent:
uv sync

# Run (dev mode)
uv run daobidao
uv run daobidao -k KEY_FN           # custom hotkey (macOS Fn key)
uv run daobidao -k KEY_RIGHTALT     # custom hotkey
uv run daobidao --no-tray           # no system tray
uv run daobidao --no-preload        # skip model preload
uv run daobidao --verbose           # full structured logs on stderr, level DEBUG unless config.yaml sets log_level explicitly
uv run daobidao --quiet             # no terminal output at all
uv run daobidao --allow-multiple    # skip single-instance kill (devs running 2+ in parallel)
uv run daobidao -c /path/config.yaml
# Equivalent invocation (bypasses the console script wrapper):
uv run python -m daobidao

# Lint (ruff)
uv run ruff check .

# Tests (round 15 framework, expanded in round 26)
uv run pytest                                # full suite, 434 cases, ~5min (incl. real Qwen3 0.6B + 1.7B smoke), prints coverage
uv run pytest tests/test_qwen3_asr.py -v     # one file
uv run pytest --cov-report=term-missing      # show un-hit lines
uv run pytest --cov-report=html              # generate htmlcov/index.html
uv run pytest --no-cov                       # turn off coverage (faster for single-test debug)
uv run pytest --deselect tests/test_qwen3_asr.py --deselect tests/test_qwen3_runner.py  # skip STT tests if model isn't cached yet

# Build wheel locally (for testing, not for release)
uv build
# Releases are cut by pushing a git tag v<version> — see .github/workflows/release.yml
```

Test scope (`tests/`): `config_manager` (including the sensevoice→qwen3 auto-migration), `version`, `settings_server` (full HTTP roundtrip on a real server bound to a tmp port, including the `/api/stt/switch_status` polling endpoint), the `backends/hotkey_*` 300ms combo state machine (parametrized over both backends), `backends/autostart_*` (plist / .desktop file generation), `backends/input_*` shell-out order, `stt/` factory, `stt/qwen3/*` (every module: `_feature` with a Whisper golden fixture, `_tokenizer`, `_prompt`, `_postprocess`, `_onnx_runner` against the real 0.6B + 1.7B models, and `qwen3_asr.py` end-to-end on `tests/fixtures/zh.wav` — a 10.6s self-recorded sample of 出师表 — also parametrized over both variants), `updater`, `__main__` shutdown + STT hot-switch worker. **Not tested**: `recorder.py`'s capture path (mic hardware; its `probe()` / pactl parsing *is* covered by `test_recorder_probe.py`), overlays (GTK / Cocoa), `__main__.main()` CLI/orchestration, real keyboard / TCC permission paths — those still need manual sanity checks. `tests/conftest.py` injects fake `pynput` / `evdev` modules into `sys.modules` so platform-specific backends import on either OS, and exposes session-scoped `stt_0_6b` / `stt_1_7b` fixtures (each calls `Qwen3ASRSTT.load()` once → modelscope cache hit on warm runs, network fetch on cold runs); path fixtures (`qwen3_*_model_dir`, `qwen3_tokenizer_dir`) reach back into `stt.cache_root`. CI runs ubuntu-only with `actions/cache@v5` caching `~/.cache/modelscope/hub`.

Coverage (round 37): overall ~70% line coverage (61% before round 37, 51% before round 26). The `stt/qwen3/` subpackage is 100% covered across all 8 modules. `config_manager` / `autostart_*` 90-100%, `settings_server` ~90%, `hotkey_*` state machine 54% (only listen loops / `start` / `stop` missing). The uncovered remainder is mostly `__main__.main()` CLI wiring (lines 429-665), `recorder.py`, `overlay_*.py` — all deliberate gaps, predating round 26.

The STT smoke tests download ~990 MB of ONNX + tokenizer for the 0.6B variant (and optionally ~2.4 GB for 1.7B) under `~/.cache/modelscope/` on first run (exact layout is modelscope's business and differs between versions — see the note below). CI caches via `actions/cache@v5` keyed on `modelscope-qwen3-asr-v1` (bump to invalidate). Locally the model is usually already cached from running `daobidao` itself; if not, expect the first `pytest` invocation to be slow. Point `DAOBIDAO_QWEN3_DIR` at a pre-downloaded bundle to bypass ModelScope entirely in tests.

For STT sanity check, instantiate `daobidao.stt.qwen3.Qwen3ASRSTT(variant="0.6B")` and feed it a 16 kHz mono WAV.

## Architecture

Event-driven pipeline orchestrated by `WhisperInput` in `src/daobidao/__main__.py`:

```
HotkeyListener (daobidao.backends) → AudioRecorder (sounddevice, 16kHz mono)
                                        → daobidao.stt.Qwen3ASRSTT (onnxruntime)
                                        → InputMethod (daobidao.backends, clipboard paste)
```

Key modules (all paths relative to `src/daobidao/`):

- **`__main__.py`** — Entry point, CLI args, `WhisperInput` controller, system tray setup. Exposes `main()` for the console script. Also owns the STT variant hot-switch worker (background thread + atomic `self.stt` swap + `gc.collect` to free the old ONNX session). Startup序列在创建 `WhisperInput` 之前调用 `single_instance.kill_stale_instance(settings_port)`：发现有老实例占着 settings_port → HTTP `GET /api/pid` 验证身份 → SIGTERM → SIGKILL；`--allow-multiple` 跳过整个检测。
- **`single_instance.py`** — 单实例守门：`kill_stale_instance(port)` 用 stdlib socket 探端口、urllib 调老实例 `/api/pid` 拿 PID、`os.kill` 升级链 SIGTERM → SIGKILL。无新依赖（不引入 psutil）。详见 `docs/31-启动时清理已有实例/`。
- **`hotkey.py`** — Dispatcher: imports `HotkeyListener` from platform backend
- **`input_method.py`** — Dispatcher: imports `type_text` from platform backend
- **`overlay.py`** — Dispatcher: imports `RecordingOverlay` from platform backend
- **`backends/__init__.py`** — Platform detection: `IS_LINUX`, `IS_MACOS`
- **`backends/hotkey_linux.py`** — evdev keyboard monitoring with 300ms combo-key detection. `select()` is only used as an interruptible sleep: every wake drains **all** devices, because some USB HID keyboards' fds are never reported readable by `select()` (issue #18). Dead fds are pruned instead of killing the listener thread.
- **`backends/hotkey_macos.py`** — pynput global keyboard listener with same combo-key logic
- **`backends/input_linux.py`** — xclip + xdotool Ctrl+V paste
- **`backends/input_macos.py`** — pbcopy/pbpaste + pynput Cmd+V paste
- **`backends/autostart_linux.py`** — XDG .desktop file autostart (template read via `importlib.resources` from `daobidao.assets`)
- **`backends/autostart_macos.py`** — LaunchAgents plist autostart; `ProgramArguments` points at `sys.prefix/bin/daobidao` (works for dev venv and uv tool installs), falls back to `[sys.executable, "-m", "daobidao"]`
- **`recorder.py`** — `AudioRecorder`: sounddevice capture → WAV bytes
- **`stt/`** — STT backend package (pluggable):
  - `stt/base.py` — `BaseSTT` abstract class (`load` + `transcribe`)
  - `stt/__init__.py` — `create_stt(engine, config)` factory (lazy imports so `--help` / tests don't pay the numpy/onnxruntime/modelscope import cost). Passes optional `language_mode` / `hotwords` / `device` kwargs when present in `config`. Only `engine="qwen3"` is wired; anything else (including the legacy `"sensevoice"` string) raises `ValueError` — `ConfigManager._migrate_legacy` rewrites old configs on load, so this only fires if a user hand-edits `config.yaml`.
  - `stt/qwen3/` — Qwen3-ASR backend:
    - `qwen3_asr.py` — `Qwen3ASRSTT(BaseSTT)`: `variant` ∈ `{"0.6B", "1.7B"}`, `language_mode` ∈ `{"mixed", "auto", "zh", "en"}` (default `"mixed"`), `hotwords`, `device` ∈ `{"auto", "cpu", "cuda", "coreml"}`. Uses zero-network `local_files_only` modelscope cache probe (`_probe_local_cache`), unpadded 1s Gaussian warmup, silence trimming + 25s low-energy segmentation (no 30s zero-padding), 6s globally-normalized encoder blocks, two-stage `language None` probe + `<asr_text>` rewind (prevents single-language Chinese lock-in and hotword leakage on silence/noise), `<|endoftext|>` stop + repetition-loop + hotword-echo guards, and `configure(...)` for zero-reload runtime updates.
    - `_feature.py` — Whisper-style log-mel spectrogram (`compute_raw_log_mel` + `normalize_log_mel` + `log_mel_spectrogram(audio, max_val=None)`), bit-aligned with `transformers.WhisperFeatureExtractor` to rtol=1e-4, plus pure-numpy `trim_silence` and `split_long_audio`.
    - `_tokenizer.py` — Thin wrapper over HuggingFace `tokenizers` (Rust BPE, ~10 MB) assembling a `tokenizer.json` v1.0 payload in memory via `Tokenizer.from_str(...)` + `.compile()` when available (compatible with both `tokenizers 0.2x` and `1.0+`). No `transformers` dependency.
    - `_prompt.py` — Builds the chat-template prompt plus `format_hotwords_prompt`, `VALID_LANGUAGE_MODES`, and `LANGUAGE_MODE_PREFIX`.
    - `_postprocess.py` — `parse_asr_output(raw)`, `is_repetition_loop(token_ids)`, and `is_hotword_echo(text, hotwords)`.
    - `_onnx_runner.py` — `Qwen3ONNXRunner` + `resolve_providers(device, variant)`: 3 ONNX sessions (`conv_frontend.onnx` + `encoder.int8.onnx` + `decoder.int8.onnx`), optional CUDA/CoreML EP with automatic CPU fallback, dynamic `audio_feature_dim` introspection (0.6B → 1024, 1.7B → 2048), and absolute-position KV cache.
    - `_stream.py` — Strategy E + 6s rolling encoder window (`running_log_mel_max`) + Round 35 long-audio sliding window (`MAX_AUDIO_TOKENS=700`, `MAX_COMMITTED_TOKENS=400`), two-stage `language None` gate + `<asr_text>` rewind, `ROLLBACK_TOKENS=3`, smart boundary holdback (never splits English words, pending Chinese numerals, or replacement keys), `<|endoftext|>` stop, and repetition/hotword-echo guards.
- **`postprocess/`** — Pure-Python, zero-new-dependency text post-processing package:
  - `itn.py` — Context-aware Chinese ITN (`normalize_chinese_numbers`, `ends_with_pending_numeral`) protecting idioms, fixed phrases, adverbial `一点`, weekdays, and approximate pairs (`三五天`, `两三个`).
  - `casing_dict.py` — Background 7-day TTL sync (`CasingDictManager`) from `huacnlee/autocorrect` (`.autocorrectrc.template`) and `made-in-common/case-police` JSON presets via jsDelivr primary + GitHub raw fallback, with safety filtering, local atomic cache, offline fallback to built-in `_CANONICAL_CASING`, and ASCII hotword casing extraction (`extract_hotword_casing`).
  - `text_formatter.py` — `compile_casing_pattern`, `normalize_english_casing` (supporting injected `casing_map`/`pattern`), `format_cjk_latin_spacing` (with streaming `prev_char` boundary spacing), `clean_mixed_punctuation`, and opt-in `remove_oral_fillers`.
  - `replacements.py` — User custom replacement dict (`apply_replacements`, `parse_replacements_text`, `format_replacements_text`, `ends_with_replacement_prefix`).
  - `llm_polish.py` — Optional stdlib `urllib` OpenAI-compatible / Ollama polish client (`LLMPolishConfig`, `polish_text`, `probe_llm_connection`), defaulting to `qwen3.5:4b` with `disable_thinking=True`, provider-aware thinking suppression, automatic HTTP 400/422 retry without extra params, `<think>` tag stripping, and timeout/error/length-explosion fallback.
  - `pipeline.py` — `PostProcessConfig`, `TextPostProcessor`, and `normalize_hotwords_list` (runs offline `process` and append-only `process_stream_delta`).
- **`config_manager.py`** — YAML config with platform-aware paths and defaults including `qwen3.{language_mode,device,hotwords}`, `postprocess.*`, and `llm_polish.*` (round-trip safe via `yaml.safe_dump`); dev mode detects repo root via `.git` + `pyproject.toml` marker, reads example config from `daobidao.assets` via `importlib.resources`. `_migrate_legacy(cfg)` rewrites `engine=sensevoice` + any `sensevoice.*` block into `engine=qwen3` + `qwen3.variant="0.6B"` on load, then auto-persists if changed. `_deep_merge` uses `copy.deepcopy` (not shallow) so `DEFAULT_CONFIG` can't be mutated through a returned dict.
- **`settings_server.py`** — Built-in HTTP server serving web UI + REST API for settings. Exposes `GET /api/stt/switch_status`, Round 36 model management endpoints (`/api/models/{status,download,cancel}`), `GET /api/postprocess/casing_dict`, `POST /api/postprocess/casing_dict/refresh`, and `POST /api/llm/test`.
- **`version.py`** — `__version__` from `importlib.metadata.version("daobidao")`, `__commit__` from package-data `_commit.txt` if present (release flow may write it) or `git rev-parse HEAD` fallback in dev mode
- **`assets/`** — Package data: `daobidao.png` (tray icon), `daobidao.desktop` (Linux autostart template, `Exec=daobidao` relies on PATH), `config.example.yaml`, `settings.html`, `locales/{zh,en,fr}.json`. Accessed via `importlib.resources.files("daobidao.assets")`.

## Key Technical Decisions

- **Platform abstraction via `backends/`**: runtime dispatch based on `sys.platform`, no abstract base classes
- **Clipboard paste** over direct typing: avoids CJK encoding issues on both platforms
- **Web UI settings** over native GUI: cross-platform, uses stdlib `http.server`
- **300ms delay** on modifier key press: detects combo (e.g., Ctrl+C) vs single trigger
- **Hybrid Execution Provider resolution with CPU fallback**: `resolve_providers(device, variant)` keeps 0.6B on CPU by default and auto-enables `CUDAExecutionProvider` for 1.7B when available (`device: "auto" | "cpu" | "cuda" | "coreml"`), falling back cleanly to `CPUExecutionProvider` if session init fails.
- **Qwen3-ASR over SenseVoice-Small**: SenseVoice recognized only keywords / rough shape on many real utterances (we wrote keyword-match assertions, not exact-text assertions, in its tests). Qwen3-ASR-0.6B produces exact-text matches on the same audio — the quality gap is large enough to justify ~5× the model size (990 MB vs 231 MB). The 1.7B variant is available via the settings-page dropdown for users who want max accuracy at ~2.4 GB.
- **ModelScope distribution via `zengshuishui/Qwen3-ASR-onnx`**: community-maintained ONNX export of the official Qwen3-ASR weights. Single repo hosts both variants side-by-side under `model_0.6B/` and `model_1.7B/`; `allow_patterns` avoids pulling the wrong one. `snapshot_download` lands files somewhere under `~/.cache/modelscope/` — **never hardcode or recompute that path**. Since modelscope 1.40 the call delegates to `modelscope_hub` and the layout is chosen at runtime by its `find_reusable_legacy_repo_dir()` across four historical layouts (`models/<owner>--<name>/snapshots/<rev>/`, `hub/models/<owner>/<name>/`, …). The only trustworthy path is the one modelscope returns: `Qwen3ASRSTT.cache_root` after a successful `load()`, or the return value of `snapshot_download` itself (round 37 — `DownloadManager.set_cache_root`). The base `modelscope` pip package is only ~36 MB with minimal transitive deps — torch / transformers / scipy are hidden behind extras like `[framework]`, which we don't install.
- **Offline startup: ask modelscope whether the cache is enough before touching the network**: `Qwen3ASRSTT.load()` first calls `snapshot_download(..., local_files_only=True)` — a zero-network cache probe that returns **modelscope's own** cache root, so we still never compute the layout ourselves. That local-only branch only checks "directory non-empty" (`modelscope_hub`), so the probe double-checks `_required_cache_files(variant)` (the 3 ONNX + the three tokenizer files `Qwen3Tokenizer` actually opens) before trusting it; any miss falls through to the previous download path unchanged. This is what lets a warm-cache machine start with no network at all (a stale/broken GNOME proxy used to make startup hang or die). The probe triggers a benign "confirm the cached file is for revision" WARNING, logged by `modelscope` (<1.40: its own stderr handler with `propagate=False`, so it bypasses our console channel and even `--quiet`) or `modelscope_hub.download` (>=1.40). It is dropped by a message filter on both loggers for the probe's duration — a filter, not `setLevel`, because modelscope's `get_logger()` resets the level to INFO on every call. Consequence of the probe: once a variant is fully cached, `load()` never contacts ModelScope again, so upstream re-exports are **not** picked up automatically (see "Upgrading the Qwen3-ASR model").
- **Log-mel feature extraction handwritten to match Whisper exactly**: ~100 lines of pure numpy in `stt/qwen3/_feature.py`, bit-aligned with `transformers.WhisperFeatureExtractor` (rtol=1e-4 golden test). Rolling our own avoids `librosa` / `scipy` / `transformers` as dependencies and keeps the STT stack at `onnxruntime + tokenizers + modelscope + numpy`.
- **Tokenization via HF `tokenizers` (Rust), not `transformers`**: Qwen3-ASR ships `vocab.json` + `merges.txt` + `tokenizer_config.json` (no `tokenizer.json` fast snapshot), so we rebuild a byte-level BPE tokenizer at load time with the 62 added tokens. The `tokenizers` wheel is ~10 MB vs `transformers`'s ~100 MB and a much heavier transitive graph.
- **Absolute-position KV cache + `cache_position` input**: the ONNX decoder takes `cache_position` as an explicit input, so we allocate a single fixed-size cache buffer (`(1, 1200, 8, 128)` per layer, both K and V, × 28 layers) and rewrite slices in place as generation advances. Round 27 streaming reuses this directly — no cache-shape renegotiation between chunks.
- **Hot-switch STT variant via background thread + atomic swap**: user picks 0.6B/1.7B in the settings-page dropdown → `WhisperInput._switch_stt_variant` runs in a background thread, builds a new `Qwen3ASRSTT`, calls `.load()` (download + warmup), then atomically assigns `self.stt = new_stt` and `gc.collect()`s the old ONNX session. The `/api/stt/switch_status` endpoint + dropdown polling gives the user progress feedback; in-flight transcriptions keep pointing at the old session because the atomic swap doesn't interrupt them.
- **Parsing machine output happens under a locked locale**: `recorder.py` shells out to `pactl` with `env={**os.environ, "LC_ALL": "C", "LANGUAGE": ""}`. `pactl` translates its field names (`Name:` → `名称：`, `Ports:` → `端口：`), so on a Chinese desktop the un-locked parser matched nothing and reported "no microphone" with a mic plugged in (round 37). Note `env=` replaces the environment wholesale — copy `os.environ` or pactl loses `XDG_RUNTIME_DIR` and can't reach the audio server. Same rule applies to any future shell-out we parse.
- **Console channel, not "all logs" or "no logs"**: `configure_logging(console=True)` (the default) attaches a plain-text stderr handler that passes **every WARNING+** plus an INFO allowlist of once-per-startup milestones (`_CONSOLE_INFO_EVENTS` in `logger.py`). `--verbose` swaps it for the full `ConsoleRenderer`; `--quiet` drops it. Round 34 had silenced the terminal completely, which made a 7-minute first-run model download look like a hang; round 37 restored feedback without bringing back INFO spam.
- **macOS uses pynput**: requires only Accessibility permission for global key monitoring (Input Monitoring is NOT needed — that's for `kCGHIDEventTap`, we use `kCGSessionEventTap` + listen-only). First run installs `~/Applications/Daobidao.app` — a minimal Objective-C launcher that `dlopen`s libpython and runs `daobidao` in-process. TCC attributes the permission to "Daobidao" rather than the Python interpreter.
- **PyPI distribution only**: no `.app` / `.deb` / `.dmg` bundles. Round 14 deleted all of `packaging/`, `scripts/build.sh`, `scripts/run_macos.sh`, and the self-rolled `stt/downloader.py` / `stt/model_paths.py`. The premise is: in an immature project, chasing "one-click installer for non-technical users" was premature optimization; PyPI is the right baseline, fancy installers can come later once the foundation is proven

## Ruff Configuration

Configured in `pyproject.toml`. Line length 80.

**`select`, not `extend-select`** — deliberate. `extend-select` adds to *ruff's own default set*, which grows between releases: ruff 0.16 promoted a batch of rules into the default set and the project went red by 36 with nobody touching the code. Under `select` the rule set is entirely ours, so upgrading ruff only changes how already-selected rules behave — it can't add a whole new category. Don't change it back.

Selected: `E` / `F` / `W` (pycodestyle + pyflakes), `I` (isort), `N` (pep8-naming), `UP` (pyupgrade), `B` (bugbear), `SIM`, `C4`, `RUF`, `PIE`, `PERF`, `ISC`, `EXE`, plus pylint's `PLC` / `PLE` / `PLW` (deliberately no `PLR` — those are refactor opinions).

Ignored, each for a reason: `RUF001` / `RUF002` / `RUF003` (full-width punctuation is normal in a Chinese project), `E501` (long lines are `ruff format`'s job), `PLC0415` (function-level imports are the lazy-import design described above — the STT factory, `__main__`, and the platform backends all rely on it). `BLE` is **not selected at all**: all 8 blind excepts are intentional — 3 ferry an exception across a thread boundary, 5 are shutdown / cleanup / HTTP-handler catch-alls.

`extend-exclude = ["docs"]` — ruff 0.16 started formatting Python code blocks inside Markdown, and `docs/` holds per-round snapshots that a later formatter must not rewrite.

`PLW1510` means every `subprocess.run` carries an explicit `check=`. It is a real decision each time, not boilerplate: `check=True` where a silent non-zero would lose user data (the clipboard-paste path), `check=False` where the caller inspects `returncode` itself or the call is genuinely best-effort (TCC resets, clipboard restore).

The ruff version has **three** sources that must stay in sync — `uv.lock`, the `ruff>=` floor in `[dependency-groups] dev`, and `rev:` in `.pre-commit-config.yaml`. CI runs `uv run ruff check .` rather than `uvx` so it uses the locked version.

## Dependencies

Managed with `uv`. All packages come from the Tsinghua PyPI mirror in dev; `uv.lock` pins everything. The STT runtime stack is:

- `onnxruntime` (~16 MB, Microsoft official)
- `tokenizers` (~10 MB, HuggingFace Rust BPE; replaces round-25's `sentencepiece`)
- `modelscope` (~36 MB base install — `filelock / packaging / requests / tqdm / urllib3` + modelscope itself; torch / transformers / scipy are hidden behind extras like `[framework]` which we do NOT install)
- `numpy` + `pyyaml` (shared)
- `soundfile` — WAV/FLAC decode in `tests/test_qwen3_runner.py` (also shipped as a runtime dep; cheap)

No torch, no torchaudio, no transformers, no funasr, no sherpa-onnx, no kaldi-native-fbank, no sentencepiece.

Model files for the 0.6B variant (~990 MB: 3 ONNX + tokenizer dir) are downloaded on first `Qwen3ASRSTT.load()` via `modelscope.snapshot_download` and land under `~/.cache/modelscope/` (layout picked by modelscope at runtime; read `cache_root` rather than assuming one). Switching to 1.7B downloads the second bundle (~2.4 GB) alongside. After one successful download the app is fully offline. Cache is managed by the `modelscope` library itself (content addressing + validity metadata).

## Upgrading the Qwen3-ASR model

Existing installs will **not** pick up a new upstream export on their own: `load()` returns early from the zero-network cache probe whenever all `_required_cache_files(variant)` exist, and only calls the online `snapshot_download` on a cache miss. The local-only branch ignores `revision=` (that is exactly what the benign WARNING says), so pinning a new revision alone does **not** force a refresh — either change the probe's acceptance criteria in code, or have users delete the cached bundle under the path shown by `Qwen3ASRSTT.cache_root`.

When the upstream ModelScope repo pushes a new ONNX export:

1. Test manually in a dev venv whether the new revision still works (on a cache miss, snapshot_download defaults to the repo's default branch — usually `master` — so a fresh download picks up the latest)
2. If you want to pin to a specific revision, pass `revision="<tag-or-commit>"` to the `snapshot_download` call inside `Qwen3ASRSTT.load()` in `src/daobidao/stt/qwen3/qwen3_asr.py`
3. No SHA256 lock to update — `modelscope` verifies file integrity via its own metadata (content-length + per-file hash from the repo manifest)
4. If the ONNX graph changes its IO schema (new inputs/outputs, renamed tensors), run `scripts/spike_qwen3_onnx.py` against the new bundle and compare against the PLAN-documented schema in `docs/26-Qwen3-ASR替换SenseVoice/` — the runner introspects layer count / kv shape / audio_feature_dim dynamically, but a new input name would require code changes.

## Distribution & Release

End users install from PyPI:

```bash
uv tool install daobidao
```

This is the **only** supported install path. The in-app auto-updater only
recognizes uv-tool installs; other installation methods (pipx, bare pip) will
see the updater banner but the "Update now" button only prints a manual upgrade
hint instead of shelling out to pip/pipx.

Release flow (maintainer):

1. Bump `version` in `pyproject.toml`, commit, push to master
2. `git tag v<version> && git push --tags`
3. `.github/workflows/release.yml` is triggered by the tag, verifies tag matches pyproject version, runs `uv build`, publishes to PyPI via OIDC Trusted Publishing (no API token), and creates a GitHub Release with the dist artifacts attached
