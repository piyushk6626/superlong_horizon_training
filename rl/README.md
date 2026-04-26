# Fashion Store RL pipeline

End-to-end Tinker-based RL training for `openai/gpt-oss-120b:peft:131072` on the
19-episode Fashion Store environment, mirroring [`infrence2.py`](../infrence2.py)
- **including** its multi-round OpenAI-style tool dance (`buying_search`,
`social_media`, `edit_notes`).

```
GPT-5.4 traces -->  SFT warmup (LoRA r=32) --> GRPO (full 30-window rollouts) --> infrence2-style eval
                    rl/sft_warmup.py            rl/train_rl.py                    rl/inference_rl.py
```

The reward signal, action format, tool definitions, and per-window observation
text are identical to the existing inference scripts, so the SFT teacher and the
RL student are graded on the same `clamp(0.5 + profit_earned / starting_capital, 0, 1)`
scale defined in [`server/fashionStoreEnv_environment.py`](../server/fashionStoreEnv_environment.py).

## What's in this folder

| File | Role |
|---|---|
| [`rl/__init__.py`](__init__.py) | Package marker. |
| [`rl/fashion_store_env.py`](fashion_store_env.py) | `FashionStoreRLEnv(Env)` — Tinker `Env` wrapping an in-process `FashionstoreenvEnvironment` with the multi-turn tool-dispatch state machine, P30/+0.2/`0.0` shaping defaults. |
| [`rl/dataset.py`](dataset.py) | `FashionStoreRLDataset(RLDataset)` over the 16 train episode dates; ships `FashionStoreEnvGroupBuilder` (one per episode) with `group_size=2`. |
| [`rl/sft_warmup.py`](sft_warmup.py) | Tinker SFT loop on the JSONL traces with the P30 reward-floor filter on by default; saves the `sft_warmup` checkpoint. |
| [`rl/train_rl.py`](train_rl.py) | Main GRPO loop (`importance_sampling`), JSONL metrics, matplotlib reward/loss/eval/tool-rounds curves, periodic checkpoints, optional KL penalty against the SFT reference. |
| [`rl/inference_rl.py`](inference_rl.py) | `infrence2`-shaped runner over all 19 episodes via Tinker's OpenAI-compatible sampler at the trained checkpoint URL. |

Sibling scripts under [`scripts/`](../scripts/):

| Script | Role |
|---|---|
| [`scripts/collect_sft_traces.py`](../scripts/collect_sft_traces.py) | Drives [`infrence2.py`](../infrence2.py)-style flow with GPT-5.4 over all 19 episodes; emits `data/sft/sft_traces.jsonl` with the **complete multi-round message stack** plus `env_reward` per window. |
| [`scripts/launch_rl_runs.py`](../scripts/launch_rl_runs.py) | Launches the default RL experiment from the SFT checkpoint, aggregates `logs/rl_runs/runs_summary.md` + aggregate curves. |

## Install

```bash
pip install -e ".[rl]"
# or with uv:
uv pip install -e ".[rl]"
```

`[rl]` pulls in:

- `tinker` + `tinker-cookbook` — Tinker SDK, `GptOssRenderer`, `RLDataset`, `do_group_rollout`, `compute_advantages`, `assemble_training_data`, `TinkerTokenCompleter`, `checkpoint_utils`.
- `openai-harmony` — required by `tinker-cookbook` to encode/decode `gpt-oss`'s native Harmony tool-call format.
- `openai>=1.40.0` — used by [`rl/inference_rl.py`](inference_rl.py) against Tinker's OpenAI-compatible sampler.
- `matplotlib>=3.7.0` — reward/loss/eval/tool-rounds PNGs.
- `python-dotenv>=1.0.0` — loaded by every CLI to read `.env` at startup.

## Required environment variables

Copy [`.env.example`](../.env.example) to `.env` and fill in:

| Var | Purpose | Required by |
|---|---|---|
| `TINKER_API_KEY` | Auth for the Tinker service. | `rl/sft_warmup.py`, `rl/train_rl.py`, `rl/inference_rl.py`, `scripts/launch_rl_runs.py` |
| `BASE_MODEL` | `openai/gpt-oss-120b:peft:131072` (default). | `rl/sft_warmup.py`, `rl/train_rl.py` |
| `RENDERER_NAME` | `gpt_oss_high_reasoning` (default). Matches `BASE_MODEL`'s native Harmony renderer. | `rl/sft_warmup.py`, `rl/train_rl.py` |
| `RL_RUN_ID` | Identifier for the current run (drives `logs/rl_runs/<run_id>/`). Overridden per-run by `launch_rl_runs.py`. | `rl/train_rl.py` |
| `SFT_CKPT_NAME` | Tinker `tinker://` path of the SFT warmup checkpoint emitted by `rl/sft_warmup.py`. Required for Phase 2. | `rl/train_rl.py`, `scripts/launch_rl_runs.py` |
| `MAX_TOOL_ROUNDS_PER_WINDOW` | Per-window cap on tool rounds (default `4`, matches `infrence2.py`). | `rl/fashion_store_env.py` (env builder), `scripts/collect_sft_traces.py` |
| `TINKER_OAI_BASE_URL` | Override for Tinker's OpenAI-compatible sampler URL. | `rl/inference_rl.py` |
| `TINKER_SAMPLER_MODEL` | `tinker://` path of the trained sampler weights. Used if `--model` is not passed. | `rl/inference_rl.py` |
| `OPENAI_API_KEY` | Used by [`scripts/collect_sft_traces.py`](../scripts/collect_sft_traces.py) when GPT-5.4 generates SFT traces. | `scripts/collect_sft_traces.py` |

## End-to-end run

```bash
# Phase 0 - GPT-5.4 SFT data collection (all 19 episodes -> data/sft/sft_traces.jsonl)
python -m fashionStoreEnv.scripts.collect_sft_traces

# Phase 1 - SFT warmup (LoRA r=32, P30 reward-floor filter on by default)
python -m fashionStoreEnv.rl.sft_warmup \
    --traces data/sft/sft_traces.jsonl \
    --sft-reward-floor-percentile 30 \
    --run-id sft_warmup_01
# Note the printed `tinker://...checkpoints/sft_warmup` path; save it as SFT_CKPT_NAME.
export SFT_CKPT_NAME=tinker://...checkpoints/sft_warmup

# Phase 2 - one GRPO experiment, warm-started from the SFT checkpoint
python -m fashionStoreEnv.scripts.launch_rl_runs --sft-ckpt-path "$SFT_CKPT_NAME"
# Outputs:
#   logs/rl_runs/rl_run_01/{metrics.jsonl, *.png, ckpts/, summary.md}
#   logs/rl_runs/runs_summary.md  (cross-run table)
#   logs/rl_runs/runs_*_compare.png  (aggregate curves)

# Phase 3 - infrence2-style eval over all 19 episodes against the best checkpoint
python -m fashionStoreEnv.rl.inference_rl \
    --model tinker://...checkpoints/rl_final \
    --run-id rl_run_01_eval
```

## Defaults for the RL experiment

| Run | LR | KL beta | seed |
|---|---:|---:|---:|
| `rl_run_01` | 5e-4 | 0.01 | 0 |

Common: `BASE_MODEL=openai/gpt-oss-120b:peft:131072`, `RENDERER_NAME=gpt_oss_high_reasoning`,
LoRA r=32, `GROUP_SIZE=4`, `BATCH_SIZE=1`, `N_STEPS=30`, `TEMPERATURE=0.8`,
`MAX_TOKENS_PER_TURN=30000`, `MAX_TOOL_ROUNDS_PER_WINDOW=4`, `CKPT_EVERY=5`.
Train on the first 16 episodes
(`2026-01-01` … `2026-08-14`); evaluate on the held-out 3 (`2026-08-29`,
`2026-09-13`, `2026-09-28`) every 5 steps.

`BATCH_SIZE=1` is the default with `GROUP_SIZE=4`, giving four trajectories per
RL step. Increase to `--batch-size 2` when you want eight trajectories per step
and have enough rollout budget.

## Locked-in shaping defaults

These are the three behaviours wired into the env / SFT loader by default. Each
has a CLI flag for ablation, but the defaults below are what the launcher uses.

1. **SFT trace filtering by reward percentile (P30 floor).** [`scripts/collect_sft_traces.py`](../scripts/collect_sft_traces.py)
   records `env_reward` per window; [`rl/sft_warmup.py`](sft_warmup.py)
   drops every window whose reward is below the 30th percentile of the whole
   collected pool before tokenizing. Toggle: `--sft-reward-floor-percentile 30`
   (set to `0` to disable).
2. **Long-horizon reward shaping (additive, +0.2 weight).** On the *terminal*
   Tinker turn, `final_reward += 0.2 * (final_cumulative_profit_inr / starting_capital_inr)`.
   `starting_capital_inr` is captured during `initial_observation()`. Toggle:
   `--final-profit-bonus-coef 0.2`.
3. **Hard crash penalty = 0.0 on episode-ending insolvency.** When the inner
   env reports `done` *and* `metadata.done_reason == "bank_balance_below_zero"`,
   the terminal turn's reward is overridden to `0.0` (skipping the +0.2 bonus
   for that trajectory). Centered against a group of solvent rollouts this
   becomes a strong negative advantage. Toggle: `--crash-reward 0.0`.

## Per-run telemetry

Every run dir under `logs/rl_runs/<run_id>/` gets:

- `metrics.jsonl` — one row per RL step: `mean_episode_return`, `max_episode_return`, `p50_episode_return`, `frac_degenerate`, `loss`, `n_datums`, `mean_traj_tokens`, `mean_tool_rounds_per_window`, `frac_crashed`, `wall_clock_s`, plus `phase=eval` rows every `--eval-every` steps.
- `reward_curve.png`, `loss_curve.png`, `tool_rounds_curve.png`, `eval_curve.png` — auto-refreshed each step.
- `ckpts/ckpt_step_NNNN/` — Tinker checkpoint dirs (`--save-every 5` by default).
- `summary.md` — final scoreboard, best step, links to checkpoints.

The launcher additionally writes `logs/rl_runs/runs_summary.md` with
final/best returns + losses across launched runs, plus
`logs/rl_runs/runs_reward_compare.png` / `runs_loss_compare.png` / `runs_eval_compare.png`.

## Tool-call format (gpt-oss-120b)

`gpt-oss-120b` is natively trained on the OpenAI Harmony format with first-class
`tool_calls`. The cookbook ships `GptOssRenderer` (`gpt_oss_high_reasoning`)
which renders tool definitions, `Message.tool_calls`, and `role="tool"` results
losslessly. As a result the same multi-round tool dance from `infrence2.py` is
preserved end-to-end:

- SFT warmup learns from the full `[system, user, assistant(tool_calls), tool, ..., assistant_final]` stacks (no flattening).
- RL rollouts use `TinkerTokenCompleter` with the same renderer, so each `policy.sample()` call returns one assistant `Message` whose `tool_calls` we dispatch via `infranse._execute_tool_call` against the in-process env.
- Held-out eval hits Tinker's OpenAI-compatible sampler from `rl/inference_rl.py` using `AsyncOpenAI`, identical in shape to how `infrence2.py` calls GPT-5.4.

## Train / eval split

| Split | Episodes |
|---|---|
| Train (16) | `2026-01-01`, `2026-01-16`, `2026-01-31`, `2026-02-15`, `2026-03-02`, `2026-03-17`, `2026-04-01`, `2026-04-16`, `2026-05-01`, `2026-05-16`, `2026-05-31`, `2026-06-15`, `2026-06-30`, `2026-07-15`, `2026-07-30`, `2026-08-14` |
| Eval (3, held out) | `2026-08-29`, `2026-09-13`, `2026-09-28` |

Held-out eval episodes are festival-heavy on purpose — they are the most
sensitive probe of whether the RL student has learned to plan inventory and
pricing rather than to memorize teacher trajectories.
