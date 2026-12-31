# AxiomProof 0.1.1

A standalone, model-independent Python package for compiler-guided Lean proof generation.
No model weights, provider accounts, training, downloads, or third-party Python packages
are required by AxiomProof itself. Models and project tools are supplied by the user.

## First install (WSL)

Use the active Python environment you actually want. The existing benchmark and
`lean-lsp-mcp` are optional; no second environment is required.

```bash
source ~/venv/bin/activate
python -m pip install /mnt/e/LocalModels/axiomproof-0.1.1-py3-none-any.whl
axiomproof --version
axiomproof check
```

The wheel is local, not published to PyPI. The source archive can instead be unpacked
and installed with `python -m pip install .` or `python -m pip install -e .`.

Linux/WSL is the supported proof execution target in this release. Git, elan, Lake,
Lean, Bubblewrap, prlimit and compiled project imports are required for verification.
The project must be trusted, including its installed dependencies and build scripts.
AxiomProof does not install or upgrade Lean, Rust or native tools.

## Select models, not providers

AxiomProof uses a simple generation protocol: input is a prompt, output budget,
temperature, seed and timeout; output is text, optional finish reason and token usage.
The proof verifier never depends on model choice.

```bash
mkdir -p ~/local-ai/axiomproof
axiomproof discover --root /mnt/e/LocalModels/models \
  --server ~/local-ai/llama.cpp/build/bin/llama-server \
  --context 8192 --output ~/local-ai/axiomproof/models-all.json
axiomproof models --config ~/local-ai/axiomproof/models-all.json
```

Without a quantization filter all GGUFs are considered. For a smaller inventory use
`--quant 'q4|mxfp4'`, `--quant q6`, `--quant q8`, or `--quant 'bf16|f16'` and
a different output filename. Quantization matching is based on filenames, not tensor
metadata. Discovery validates GGUF header and all split-file headers, not full tensor
integrity, runtime compatibility, or memory fit. The config has exact ids based on
relative paths (including first shard and extension) to avoid collisions. MTP and
ordinary model files are distinct. Edit each model's `args` and `context` for your
llama.cpp build and hardware; no quant or model is preferred. The managed server starts
one model at a time. If your build requires `--load-mode none`, add it to that entry's
args. Chat is the default; set `"protocol": "completion"` for raw llama.cpp completion.

### Per-run llama.cpp overrides

Both `axiomproof run` and `axiomproof campaign` accept typed overrides for
local llama.cpp models, for example:

```bash
--load-mode none --lazy-mode off --gpu-layers 99 --threads 16 \
  --context 8192 --fit off --no-warmup --repack
```

Omitted options retain the configuration defaults. Explicit options replace
their corresponding flags in the selected model's `args` (or its `context`
field) without editing the config. They do not apply to HTTP or command models.
`--threads` controls inference, separately from `--lean-threads`.
The supplied llama.cpp build must support the requested flags. Loading-mode
choices are `auto`, `none`, `mmap`, `mlock`, `mmap+mlock`, and `dio`.
Use `--load-mode none` for WSL-mounted drives if benchmarking shows mmap is slow.
CLI overrides are recorded in run/campaign settings; changing them requires
a new campaign directory. The filtered server environment is unchanged.

Other adapters are in `examples/http-models.json`. HTTP chat uses a complete
OpenAI-compatible chat-completion endpoint (e.g. llama.cpp, local servers implementing
that protocol); raw completion uses llama.cpp's /completion schema. Choose the exact
remote server model id yourself; some endpoints require `send_seed: false`.
Non-loopback HTTP destinations are refused unless `--allow-remote` is set; this
explicitly gives permission to transmit the proof source. HTTP proxy and redirects
are disabled. Set `api_key_env` to an environment variable NAME if required.
Never put credentials in the config or prompt.

For other inference systems a user-defined executable can adapt their interface:
```json
{"id":"my-adapter","backend":"command","model":"my-selected-model",
 "argv":["python","/home/user/my_model_adapter.py"]}
```
The trusted executable receives JSON on stdin (prompt, model, max_tokens, temperature,
seed, timeout) and must output JSON on stdout (text, optional usage.completion_tokens).
It runs with the user's permissions; only select trusted adapters. It is not a
model-submission sandbox. Noncompatible model formats need a suitable inference runtime.

## Safe first Lean proof: isolated demo

Extract the source archive, then copy the demo to a new directory. No Axiom projects
are modified. The demo uses core Lean, no Mathlib.

```bash
cp -r examples/demo ~/local-ai/axiomproof-demo
cd ~/local-ai/axiomproof-demo
printf '.lake/\n' > .gitignore
lake build
git init
git add Demo.lean lean-toolchain lakefile.toml .gitignore
git commit -m "Demo proof task"
axiomproof check --project "$PWD"
axiomproof task --project "$PWD" --file Demo.lean --line 2 --theorem demo_swap \
  --output ~/local-ai/axiomproof/demo-task.json
axiomproof models --config ~/local-ai/axiomproof/models-all.json
read -r -p "Copy exact selected model id: " MODEL
axiomproof run --project "$PWD" \
  --task ~/local-ai/axiomproof/demo-task.json \
  --config ~/local-ai/axiomproof/models-all.json --model "$MODEL" \
  --candidates 8 --seconds 180 --startup-timeout 1800 \
  --output ~/local-ai/axiomproof/demo-run-$(date +%Y%m%d-%H%M%S)
```

The same command works with any selected adapter. Repeat `--model "$OTHER_ID"`
to try fallback models sequentially, stopping after the first verified patch.
Each model receives its own budget. No model is selected automatically.

## Real project

1. Use a clean committed checkout at the repository root, with the pinned Lean and
   compiled/importable dependency builds (typically `lake build` of dependencies).
2. `axiomproof scan --project /path/to/checkout --output /outside/holes.json` inventories
   indented standalone sorry lines. It is NOT a Lean AST parser: review each candidate.
3. `axiomproof task --project ... --file ... --line ... --theorem ... --output ...`
   freezes one chosen hole, exact source hash, theorem name and git commit. The fully
   qualified public theorem must be importable. Use the actual project axiom policy:
   default is **zero axioms**; append e.g. `--allow-axiom propext` only if already
   permitted by the project. Classical.choice and Quot.sound are other supported
   standard foundations. No arbitrary axioms and no sorryAx are accepted for candidates.
4. `axiomproof run ...` checks the baseline first (the selected theorem must depend
   on sorryAx), searches 1–100 candidate bodies with diverse strategies and bounded
   Lean feedback repair, validates each candidate in a fresh sandbox, and separately
   imports its compiled module to audit the theorem. It never prompts for arbitrary
   file edits; only the approved hole is replaced. Add `--knowledge PATH` for a
   reviewed project guide (up to 32,000 characters, no automatic retrieval).
   External compiled Lean dependency paths outside .lake/toolchain need explicit
   approval with `--dependency-root /exact/compiled/dependency/path` (repeat if needed).
   This exposes only matching LEAN_PATH entries read-only inside the sandbox.
5. Inspect result.json, baseline.log, candidate-*.lean/.log and proof.patch. A patch
   is produced only on independent target-axiom success, frozen-source recheck, and
   Git apply dry run. The original source is unchanged. Review it and run the project's
   full build, tests, and existing audit before any integration. Example:
   `git apply --check /path/to/proof.patch` then, if approved, `git apply /path/to/proof.patch`.
   No automatic commit, push or merge.

The compiled-import verifier uses the existing project's cached .olean dependencies.
It does not replace a clean full-project rebuild or repository-specific audits.
Files with private/unexported theorems, exotic identifiers, non-standalone sorry,
module-specific relative paths, or unsupported generated code may need a different
workflow. Only one reviewed hole is solved per invocation; separate patches touching
the same file are not automatically composed. No unattended cross-task dependency
scheduler, resume/retry queue, LSP integration, or auto modification in this v0.1.
Candidate count and completion budgets are bounded per model; token counts are charged
from backend reports or reserved maximum when absent, not a tokenizer-exact cap for
uncooperative endpoints. A model may still have its own context limitations.

## Quantization benchmark (existing S1.1)

AxiomProof does not change benchmark tasks or scores. The compatibility command
forwards to the already installed benchmark runner.

```bash
cd ~/local-ai/lean-agent-benchmark
source tools/lean_env.sh
axiomproof benchmark --project "$PWD" -- discover --quant all --context 8192 \
  --output models-screen-all.json
axiomproof benchmark --project "$PWD" -- run --config models-screen-all.json \
  --models all --tasks D1-01 --candidates 2 --seconds 120 \
  --startup-timeout 1800 --max-tokens 512 --total-tokens 1024
```

This is a quick single-task functionality screen, not an accuracy ranking.
S1.1 with a fixed set of tasks, equal budgets and repeated seeds remains the
comparability benchmark. Use its own separate model config, which has a different
schema from AxiomProof's. It can take substantial time because each model loads.
No benchmark is run automatically by package installation.

## Rust / AxiomAD native pilot

The model may eventually propose Lean refinements for extracted Rust. It is never
the verification authority. Charon extracts the actual committed Rust source,
Aeneas lowers it to Lean, and the project's pinned proof runner verifies that
exact extraction, refinement, audits and semantic mutation controls. A mathematical
reference proof alone is not a native correspondence proof, and a passing native
test alone is not L4 certification.

The `native` command delegates to a **trusted existing AxiomAD** proof-batch runner
using a copy of the exact committed checkout. It explicitly requires the existing
manifest and pinned installation roots; it does not invent a proof-batch manifest,
translate arbitrary Rust, or silently change versions. By default it only plans.
The optional `--execute` runs the trusted project commands with user privileges,
out of the original working tree (not the model sandbox); the underlying runner
owns its dependency handling and native evidence checks.

```bash
axiomproof native --project "$AXIOMAD" --manifest "$MANIFEST" \
  --mathlib "$MATHLIB" --aeneas "$AENEAS" --nightly "$NIGHTLY_SYSROOT" \
  --output ~/local-ai/axiomproof/native-plan-$(date +%Y%m%d-%H%M%S)
```

For example, the supplied AxiomAD agent guide describes the existing Closure 09
manifest and a separate extrema adapter pilot. Confirm the current file paths and
exact versions on your checkout. The pilot planning note is in
`examples/axiomad-native-pilot.json`; it is not executable or a certification.
Run the plan first, then repeat with a fresh `--output` and `--execute` only when
the plan and tool pins are correct. Review the project proof receipts. No native
proof is claimed simply from process exit status.

## Verification performed for this release

Python unit tests use temporary Git repositories and mock the Lean verifier,
and validate discovery, parser, adapter calls, repair feedback, axiom rejection,
snapshot and patch safety. Live Lean compilation, Bubblewrap namespace operation
with Lean, actual LLM calls, Charon/Aeneas translation and AxiomAD proof-batch
execution require your environment and were not run while building this package.

## GitHub Actions

The [AxiomProof CI workflow](https://github.com/ahartikainen/AxiomProof/actions/workflows/ci.yml)
runs on pull requests into `main`, pushes to `main`, version tags and manual
dispatches. It has read-only repository permissions and requires no model weights,
inference service, API key, or publishing credentials.

- Python 3.11–3.14 unit checks on Linux.
- Build the wheel and source distribution, validate distribution metadata, and
  smoke-test clean installations outside the source checkout. Download
  `zip-axiomproof-package` from the workflow run's artifacts.
- A separate real Lean integration test using the pinned demo toolchain,
  Bubblewrap and a deterministic command-adapter fixture. It checks a type
  error, an unapproved transitive axiom, and a valid axiom-free proof, as well
  as patch applicability and source immutability. Download
  `zip-axiomproof-lean-evidence` for logs and receipts.

The integration job requires the actual sandbox; it fails if the runner does
not support the needed namespaces. The fixture is not an LLM benchmark.
CI does not publish to PyPI, create releases, or automatically merge changes.
The package artifact tests distribution integrity, not the success of the
separate Lean integration job: review both job statuses before using the package.

## Replay saved responses (0.1.1)

A valid response may contain the frozen declaration immediately followed by its
proof. AxiomProof can discard a matching declaration header (whitespace variation
only) for a reviewed hole that begins the tactic body. It does not adopt the
model's statement, imports or additional commands. Mismatching declarations and
forbidden tokens remain rejected; all recovered bodies require the existing
independent Lean kernel and axiom checks. More complex proof holes still require
a tactic-body response.

To retry previously saved responses after a parser or verification fix, without
loading the model, use a fresh output directory:

```bash
axiomproof replay --project /path/to/unchanged/checkout \
  --run /path/to/old/run --output /path/to/new/replay-run
```

Replay checks the exact original task snapshot and baseline again, records the
original response hashes, and never modifies previous run evidence. It requires
the same compiled dependencies (and explicit external roots, if any). Live runs
also report model startup progress and parser rejections; a format-only failure
is distinguished from rejected Lean proofs.

## Persistent proof campaigns (0.2.0)

Campaigns process a **reviewed, frozen queue** in model-major order. A local
llama-server stays loaded for multiple independent proof tasks; only one model
is started at a time. HTTP and trusted command adapters remain selectable.
For a command adapter, AxiomProof reuses the adapter, not necessarily its
underlying model process.

- `fallback`: stop attempting a task once any selected model verifies it.
- `compare`: attempt every selected model on every eligible task.
- `--seconds`: wall-clock budget **per invocation**, including baseline checks,
  startup and search. Process shutdown, local Git operations and a bounded HTTP
  health request can extend the deadline slightly.
- `--task-seconds`, `--candidates`, `--max-tokens`, `--total-tokens`:
  per model/task limits. Up to 100 generation requests and distinct proof bodies;
  duplicates are not checked twice within a trial.
- `--lean-threads 2`: limits Lean compile and independent audit workers; a
  detected resource failure retries verification once within the same budget.
  Compiler failures feed the existing branch-and-repair search; resource failures
  and verification timeouts are recorded separately and remain retryable.
- `--resume`: keep the same output directory, queue, model IDs/configuration,
  knowledge file and search settings. Only the invocation time budget can
  change. Completed pairs are skipped; interrupted, infrastructure-failed or
  campaign-deadline-cutoff pairs get a new attempt directory. A normal completed
  but unsuccessful task is not repeated. The resumed trial starts from scratch
  for that pair, not from its previous search tree.
- Output is patch-only. No automatic application, commit or push. Each patch is
  independently verified against its original snapshot, not against other
  generated patches. Review, combine and re-verify before integrating them.

### First run: existing v0.2 benchmark

The following adapts the existing catalog (30 tasks, levels 1–6), preserving its
statements, preludes and imports and allowing the same three standard Lean
axioms. It creates a separate Git fixture and uses the existing compiled Mathlib
dependency cache. It does not update or download Mathlib. The original project
must have its pinned Lean toolchain and populated Lake package cache. Do not run
`lake update` in the fixture; it shares the trusted package cache.

```bash
WORK=~/local-ai/axiomproof-work
BENCH=~/local-ai/lean-agent-benchmark
FIXTURE="$WORK/benchmark-$(date +%Y%m%d-%H%M%S)"
axiomproof benchmark-prepare --benchmark "$BENCH" --levels 1 2 --output "$FIXTURE"
axiomproof check --project "$FIXTURE/project" --dependency-root "$BENCH/.lake"
axiomproof models --config "$WORK/models.json"
MODEL="DeepSeek-Prover-V2-7B/DeepSeek-Prover-V2-7B-Q6_K.gguf"
RUN="$WORK/campaign-$(date +%Y%m%d-%H%M%S)"
axiomproof campaign --project "$FIXTURE/project" --queue "$FIXTURE/queue.json" \
    --dependency-root "$BENCH/.lake" --config "$WORK/models.json" --model "$MODEL" \
    --mode compare --seconds 1800 --task-seconds 90 --candidates 8 \
    --startup-timeout 600 --max-tokens 512 --total-tokens 4096 \
    --lean-threads 2 --output "$RUN"
```

Add repeated `--model` options for a controlled comparison. Use `--levels 1 2 3
4 5 6` for all 30 benchmark tasks. The generated benchmark is a proof-search
adaptation, not an exact reproduction of historical direct/repair/multi-lemma
experimental protocols. Baselines that fail compilation or the axiom gate are
reported separately. Review `summary.json` for model/task status, counts,
session startup times and relative evidence directories. A complete campaign
may still have zero solved tasks; CLI exit 0 means the queue completed, not
that every proof succeeded. Exit 1 means paused/retryable work remains.

### Real repository

Start with `axiomproof scan --project REPO --output holes.json`. Inspect the
source, confirm the fully qualified theorem name and allowed standard axioms,
then write a selection (example):

```json
{"schema": 1, "tasks": [
  {"id": "reviewed-hole-1", "file": "MyModule.lean", "line": 42,
   "theorem": "MyNamespace.target", "allowed_axioms": ["propext"]}
]}
```

`axiomproof campaign-plan --project REPO --selection selection.json --output
queue.json` freezes the commit, file hashes, exact hole and approved theorem.
Run `axiomproof campaign --project REPO --queue queue.json --config models.json
--model EXACT_ID --seconds 28800 --task-seconds 600 --candidates 32 --output
RUN`. Add explicitly approved dependency roots or reviewed knowledge as needed.
The project must already be built and tracked files clean. The 8-hour budget
includes model startup; repeat with `--resume` and the same output directory if
necessary. For both workflows, verified patches remain under individual
`model-NNN/task-NNN/attempt-NNN/proof.patch` paths. Baseline receipts, raw model
responses, candidate files, Lean diagnostics and audit results are retained.
Resume identifies model files by shard size and modification time, not by full
content hash; trusted compiled dependencies and external adapter internals must
also remain unchanged. Do not change them during a campaign.

## Local model screening and load diagnostics (0.2.1)

The existing `campaign` command still supports explicitly selected models.
The new `screen` command is the same resumable runner with quick comparison
defaults: 60 seconds per task, 4 candidate requests, 512 tokens per request,
2,048 tokens total and compare mode. `--all-models` explicitly selects only
local llama.cpp entries from the trusted models JSON (never HTTP or command
adapters automatically). Optional `--model-match` is a case-insensitive regex
against model IDs, e.g. `--model-match 'Q4|Q6'`. Explicit `--model` IDs can
still select any adapter, with the same remote opt-in rules.

### 1. Diagnose model loading separately

```bash
WORK=~/local-ai/axiomproof-work
MODEL="DeepSeek-Prover-V2-7B/DeepSeek-Prover-V2-7B-Q6_K.gguf"
LOAD="$WORK/load-$(date +%Y%m%d-%H%M%S)"
axiomproof load-test --config "$WORK/models.json" --model "$MODEL" \
    --load-modes auto none mmap dio --repetitions 1 \
    --startup-timeout 600 --generation-timeout 60 \
    --threads 16 --context 4096 --no-warmup --output "$LOAD"
```

Measures managed server readiness, elapsed first request, reported completion
tokens and total wall time. It does not load Lean or generate proofs. Modes
must be supported by your installed llama.cpp build. The same small prompt and
sampling settings are used; reasoning models can return empty visible text
even when they generate tokens. Failed/unsupported modes do not prevent
testing other modes. Output is checkpointed after each mode. Repetitions run
in the requested order; there is no OS cache flush, so cold versus warm cache
and deferred page faults can affect results. Use the first request plus load
time, not load time alone, when comparing. Actual decode-only rate and peak
RAM/VRAM are not measured by this command.

### 2. Quick screening in one command

Prepare a 10-task fixture with `benchmark-prepare --levels 1 2` as above, or
reuse an existing fixture. In the following, choose the exact fixture and
loading mode from the tests (example: auto):

```bash
WORK=~/local-ai/axiomproof-work
BENCH=~/local-ai/lean-agent-benchmark
FIXTURE=/path/to/existing/benchmark-fixture
SCREEN="$WORK/screen-$(date +%Y%m%d-%H%M%S)"
axiomproof screen --project "$FIXTURE/project" --queue "$FIXTURE/queue.json" \
    --dependency-root "$BENCH/.lake" --config "$WORK/models.json" --all-models \
    --seconds 43200 --task-seconds 60 --candidates 4 --max-tokens 512 \
    --total-tokens 2048 --startup-timeout 600 --lean-threads 2 \
    --memory-mib 32768 --load-mode auto --threads 16 --context 4096 \
    --no-warmup --output "$SCREEN"
```

Use `--task-limit 1` for a smaller compatibility smoke test (first frozen
task); ideally run the ten-task screen directly to avoid reloading every
model twice. To continue interrupted work use the same arguments and output
directory, add `--resume`, and choose another invocation time budget if
needed. The queue hash, optional task limit, model identity and other settings
are frozen. Missing model files are recorded as startup failures instead of
blocking unrelated models. A request that consumes the task deadline is
treated as a task budget outcome, not a model adapter failure. Campaign
deadlines are soft; process cleanup and individual requests can extend them.
The existing source/axiom checks and patch-only safeguards are unchanged.

### 3. Report and select the next stage

```bash
REPORT="$WORK/report-$(date +%Y%m%d-%H%M%S)"
axiomproof benchmark-report --run "$SCREEN" --top 8 --output "$REPORT"
```

Reports can be generated during a run from an atomic campaign checkpoint.
They include a table in the terminal and report.json, report.csv, and
shortlist.json. Ranking requires completed coverage of every non-rejected
baseline task in compare mode and at least one verified proof; unsuccessful
completed tasks count as failures. Incomplete models, startup failures,
verification infrastructure failures and fallback-mode results are not ranked.
A shortlist from a partial report is provisional. Rank by verified count
first, then verified proofs per active model hour (including startup, search,
shutdown and prior model sessions, excluding shared preflight). Time/usage
counters for the latest recorded task attempts are reported independently;
older campaigns without those fields have unknown timing/rates rather than
fabricated values. End-to-end token rate includes prompt evaluation/HTTP
overhead and is only reported if every recorded request reports usage.
Observed solves within K requests are not statistical pass@K estimates.
The shortlist freezes the original model config hash. It can select the next
comparison stage without manually typing IDs:

```bash
FULL="$WORK/benchmark-full-$(date +%Y%m%d-%H%M%S)"
axiomproof benchmark-prepare --benchmark "$BENCH" --levels 1 2 3 4 5 6 --output "$FULL"
axiomproof campaign --project "$FULL/project" --queue "$FULL/queue.json" \
    --dependency-root "$BENCH/.lake" --config "$WORK/models.json" \
    --shortlist "$REPORT/shortlist.json" --mode compare --seconds 43200 \
    --task-seconds 180 --candidates 8 --max-tokens 1024 --total-tokens 8192 \
    --memory-mib 32768 --lean-threads 2 --startup-timeout 600 \
    --load-mode auto --threads 16 --context 4096 --no-warmup \
    --output "$WORK/full-$(date +%Y%m%d-%H%M%S)"
```

This first progressive workflow is deliberately stage-by-stage: review the
screening report before starting the deeper benchmark. It does not schedule
production repositories, dynamically choose model roles or apply proof
patches. Run a fresh campaign when upgrading versions; reports can also read
earlier 0.2.0 campaign checkpoints.
