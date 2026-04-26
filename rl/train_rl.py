"""GRPO RL training loop for the Fashion Store environment.

Reads the SFT-warmup checkpoint produced by :mod:`rl.sft_warmup` (or starts
from the base model directly), then runs ``N_STEPS`` of group-relative policy
optimization against :class:`rl.fashion_store_env.FashionStoreRLEnv` using the
``gpt_oss_high_reasoning`` renderer so the multi-turn OpenAI-style tool dance
is preserved end-to-end.

Per RL step we:

1. Save weights and create a fresh ``SamplingClient`` (mandatory after every
   weight update so the policy doesn't drift).
2. Build a tool-call-aware :class:`TinkerTokenCompleter`.
3. For each :class:`FashionStoreEnvGroupBuilder` in the batch, run
   :func:`do_group_rollout` to collect a :class:`TrajectoryGroup` of
   ``group_size`` rollouts on the same starting episode date.
4. Drop degenerate (constant-reward) groups via
   :func:`remove_constant_reward_groups`.
5. Compute group-centered advantages, optionally subtract a KL penalty against
   the SFT reference checkpoint, then assemble training datums.
6. Run one ``forward_backward + optim_step`` pair (importance-sampling loss).
7. Persist a JSONL metric row + refresh the matplotlib reward/loss/eval curves.
8. Periodically run held-out evaluation and save a Tinker checkpoint.

Outputs land under ``logs/rl_runs/<run_id>/``:

- ``metrics.jsonl`` (one row per RL step + eval rows tagged ``phase=eval``)
- ``reward_curve.png`` / ``loss_curve.png`` / ``eval_curve.png`` /
  ``tool_rounds_curve.png`` (auto-refreshed)
- ``ckpts/ckpt_step_NNNN/`` Tinker checkpoint dirs
- ``summary.md`` final scoreboard

Usage::

    TINKER_API_KEY=... python -m fashionStoreEnv.rl.train_rl \\
        --run-id rl_run_01 \\
        --learning-rate 5e-4 \\
        --num-steps 30 \\
        --group-size 4 --batch-size 1 \\
        --sft-ckpt-path tinker://...checkpoints/sft_warmup
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PACKAGE_DIR = Path(__file__).resolve().parents[1]
if str(PACKAGE_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGE_DIR))

from dotenv import load_dotenv

load_dotenv(PACKAGE_DIR / ".env")

logger = logging.getLogger(__name__)

DEFAULT_BASE_MODEL = "openai/gpt-oss-120b:peft:131072"
DEFAULT_RENDERER = "gpt_oss_high_reasoning"
DEFAULT_RUN_ROOT = PACKAGE_DIR / "logs" / "rl_runs"


@dataclass
class TrainConfig:
    """Container for command-line-driven RL hyperparameters."""

    run_id: str
    log_dir: Path
    base_model: str = DEFAULT_BASE_MODEL
    renderer_name: str = DEFAULT_RENDERER
    sft_ckpt_path: str | None = None
    lora_rank: int = 32
    learning_rate: float = 5e-4
    num_steps: int = 30
    batch_size: int = 1
    group_size: int = 4
    max_tokens_per_turn: int = 30000
    temperature: float = 0.8
    max_windows: int = 30
    max_tool_rounds_per_window: int = 4
    max_format_retries_per_window: int = 1
    final_profit_bonus_coef: float = 0.2
    crash_reward: float = 0.0
    format_validity_bonus: float = 0.0
    kl_penalty_coef: float = 0.01
    kl_discount_factor: float = 0.0
    kl_reference_base_model: str | None = None
    kl_reference_ckpt_path: str | None = None
    save_every: int = 5
    eval_every: int = 5
    seed: int = 0
    base_url: str | None = None
    ttl_seconds: int = 604800
    eval_max_groups: int = 3
    metrics: list[dict[str, Any]] = field(default_factory=list)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run-id",
        default=None,
        help="Stable identifier for this run (drives the log dir name). "
        "Default: rl_run_<utc-timestamp>.",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help="Output directory. Default: logs/rl_runs/<run_id>/.",
    )
    parser.add_argument(
        "--base-model",
        default=DEFAULT_BASE_MODEL,
        help=f"Tinker base model id (default: {DEFAULT_BASE_MODEL}).",
    )
    parser.add_argument(
        "--renderer",
        default=DEFAULT_RENDERER,
        help=f"Tinker renderer name (default: {DEFAULT_RENDERER}).",
    )
    parser.add_argument(
        "--sft-ckpt-path",
        default=None,
        help="Tinker state-checkpoint path (e.g. tinker://...checkpoints/sft_warmup) "
        "to warm-start from. Defaults to a fresh LoRA adapter on the base model.",
    )
    parser.add_argument("--lora-rank", type=int, default=32)
    parser.add_argument("--learning-rate", type=float, default=5e-4)
    parser.add_argument("--num-steps", type=int, default=30)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--group-size", type=int, default=4)
    parser.add_argument(
        "--max-tokens-per-turn",
        type=int,
        default=30000,
        help="Max sampled tokens per LLM turn. Default 30000 — generous enough "
        "to cover a full RL episode's reasoning+JSON output without truncation "
        "on gpt-oss-120b (context 131072). A regular run uses ~25-30k completion "
        "tokens per episode, so the cap needs to comfortably fit a single turn's "
        "share without empty-response parse failures.",
    )
    parser.add_argument("--temperature", type=float, default=0.8)
    parser.add_argument("--max-windows", type=int, default=30)
    parser.add_argument("--max-tool-rounds-per-window", type=int, default=4)
    parser.add_argument(
        "--max-format-retries-per-window",
        type=int,
        default=1,
        help="Extra corrective turns allowed when the sampler emits blank/non-JSON action text.",
    )
    parser.add_argument("--final-profit-bonus-coef", type=float, default=0.2)
    parser.add_argument("--crash-reward", type=float, default=0.0)
    parser.add_argument("--format-validity-bonus", type=float, default=0.0)
    parser.add_argument(
        "--kl-penalty-coef",
        "--kl-beta",
        dest="kl_penalty_coef",
        type=float,
        default=0.01,
        help="KL penalty coefficient against the reference checkpoint (default: 0.01).",
    )
    parser.add_argument("--kl-discount-factor", type=float, default=0.0)
    parser.add_argument(
        "--kl-reference-base-model",
        default=None,
        help="Base model identifier to host the KL reference. Defaults to --base-model.",
    )
    parser.add_argument(
        "--kl-reference-ckpt-path",
        default=None,
        help="Optional Tinker checkpoint path for the KL reference. "
        "Defaults to --sft-ckpt-path if provided.",
    )
    parser.add_argument("--save-every", type=int, default=5)
    parser.add_argument("--eval-every", type=int, default=5)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--base-url", default=None)
    parser.add_argument(
        "--ttl-seconds",
        type=int,
        default=604800,
        help="TTL for periodic checkpoints in seconds (default: 7 days).",
    )
    parser.add_argument(
        "--eval-max-groups",
        type=int,
        default=3,
        help="Number of held-out episodes to run during periodic eval (default: 3).",
    )
    return parser


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _as_sampler_weights_url(ckpt_path: str) -> str:
    """Rewrite a Tinker ``weights/`` URL to its ``sampler_weights/`` sibling.

    SFT runs publish two artifacts at the same step: ``.../weights/<name>``
    (consumed by ``training_client.load_state_async``) and
    ``.../sampler_weights/<name>`` (consumed by
    ``service_client.create_sampling_client_async`` to spin up a frozen
    reference policy). The launcher passes the ``weights/`` URL because the RL
    trainer needs it for warm-start; we transparently rewrite it here for the
    KL reference sampler. If the URL already targets ``sampler_weights/`` (or
    looks unrecognized), return it unchanged.
    """
    if "/sampler_weights/" in ckpt_path:
        return ckpt_path
    if "/weights/" in ckpt_path:
        return ckpt_path.replace("/weights/", "/sampler_weights/", 1)
    return ckpt_path


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = max(0.0, min(1.0, pct / 100.0)) * (len(ordered) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(ordered) - 1)
    frac = rank - lo
    return float(ordered[lo] * (1 - frac) + ordered[hi] * frac)


def _summarize_groups(trajectory_groups: list[Any]) -> dict[str, Any]:
    """Pull reward + tool-round + crash stats out of a list of TrajectoryGroups."""

    returns: list[float] = []
    tool_rounds: list[float] = []
    traj_tokens: list[int] = []
    crashed = 0
    for group in trajectory_groups:
        rewards = group.get_total_rewards()
        returns.extend(float(r) for r in rewards)
        for traj, traj_metrics in zip(
            group.trajectories_G, group.metrics_G, strict=False
        ):
            metrics = dict(traj_metrics or {})
            mean_rounds = float(metrics.get("mean_tool_rounds", 0.0))
            tool_rounds.append(mean_rounds)
            crashed += int(metrics.get("crashed", 0) or 0)
            try:
                tokens = sum(len(t.ac.tokens) for t in traj.transitions)
            except Exception:  # noqa: BLE001 - logging-only path
                tokens = 0
            traj_tokens.append(int(tokens))
    n = len(returns) or 1
    return {
        "mean_episode_return": float(sum(returns) / n) if returns else 0.0,
        "max_episode_return": float(max(returns)) if returns else 0.0,
        "p50_episode_return": _percentile(returns, 50.0),
        "p10_episode_return": _percentile(returns, 10.0),
        "frac_degenerate": 0.0,
        "mean_traj_tokens": float(sum(traj_tokens) / n) if traj_tokens else 0.0,
        "mean_tool_rounds_per_window": (
            float(sum(tool_rounds) / len(tool_rounds)) if tool_rounds else 0.0
        ),
        "frac_crashed": float(crashed / n),
        "n_trajectories": int(len(returns)),
    }


def _maybe_log_metrics(path: Path, payload: dict[str, Any]) -> None:
    payload = dict(payload)
    payload.setdefault("ts", _now_iso())
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _refresh_curves(metrics_path: Path, log_dir: Path) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:  # pragma: no cover - matplotlib optional
        logger.warning("matplotlib not installed; skipping curve refresh.")
        return

    if not metrics_path.exists():
        return

    train_steps: list[int] = []
    train_rewards: list[float] = []
    train_losses: list[float] = []
    train_tool_rounds: list[float] = []
    eval_steps: list[int] = []
    eval_rewards: list[float] = []

    with metrics_path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            phase = payload.get("phase")
            step = int(payload.get("step", -1))
            if phase == "train" and step >= 0:
                train_steps.append(step)
                train_rewards.append(float(payload.get("mean_episode_return", 0.0)))
                if payload.get("loss") is not None:
                    train_losses.append(float(payload["loss"]))
                else:
                    train_losses.append(float("nan"))
                train_tool_rounds.append(
                    float(payload.get("mean_tool_rounds_per_window", 0.0))
                )
            elif phase == "eval" and step >= 0:
                eval_steps.append(step)
                eval_rewards.append(float(payload.get("mean_episode_return", 0.0)))

    plots = [
        ("reward_curve.png", "Mean episode return (train)", train_steps, train_rewards),
        ("loss_curve.png", "Importance-sampling loss", train_steps, train_losses),
        (
            "tool_rounds_curve.png",
            "Mean tool rounds per window",
            train_steps,
            train_tool_rounds,
        ),
        ("eval_curve.png", "Mean episode return (held-out eval)", eval_steps, eval_rewards),
    ]
    for name, title, xs, ys in plots:
        if not xs:
            continue
        fig, ax = plt.subplots(figsize=(8, 5))
        ax.plot(xs, ys, marker="o", linewidth=1.5)
        ax.set_xlabel("RL step")
        ax.set_ylabel(title)
        ax.set_title(title)
        ax.grid(True, linestyle="--", alpha=0.4)
        fig.tight_layout()
        fig.savefig(log_dir / name, dpi=150)
        plt.close(fig)


def _write_summary(log_dir: Path, cfg: TrainConfig, metrics_path: Path) -> None:
    train_rows: list[dict[str, Any]] = []
    eval_rows: list[dict[str, Any]] = []
    if metrics_path.exists():
        with metrics_path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if payload.get("phase") == "train":
                    train_rows.append(payload)
                elif payload.get("phase") == "eval":
                    eval_rows.append(payload)

    best_train = (
        max(train_rows, key=lambda r: float(r.get("mean_episode_return", float("-inf"))))
        if train_rows
        else None
    )
    best_eval = (
        max(eval_rows, key=lambda r: float(r.get("mean_episode_return", float("-inf"))))
        if eval_rows
        else None
    )

    summary_path = log_dir / "summary.md"
    with summary_path.open("w", encoding="utf-8") as handle:
        handle.write(f"# RL run `{cfg.run_id}` summary\n\n")
        handle.write(f"- Base model: `{cfg.base_model}`\n")
        handle.write(f"- Renderer: `{cfg.renderer_name}`\n")
        handle.write(f"- LR: `{cfg.learning_rate}` (LoRA rank `{cfg.lora_rank}`)\n")
        handle.write(f"- Sampler: temperature `{cfg.temperature}`\n")
        handle.write(
            f"- Batch x Group: `{cfg.batch_size}` x `{cfg.group_size}` "
            f"(max_windows={cfg.max_windows}, "
            f"max_tool_rounds={cfg.max_tool_rounds_per_window}, "
            f"max_format_retries={cfg.max_format_retries_per_window})\n"
        )
        handle.write(
            f"- Final-profit bonus: `{cfg.final_profit_bonus_coef}`, "
            f"crash override: `{cfg.crash_reward}`, "
            f"format bonus: `{cfg.format_validity_bonus}`\n"
        )
        handle.write(f"- KL penalty coef: `{cfg.kl_penalty_coef}`\n")
        handle.write(
            f"- Total RL steps logged: `{len(train_rows)}` "
            f"(eval rows: `{len(eval_rows)}`)\n\n"
        )
        if best_train:
            handle.write(
                f"- Best train mean episode return: `{best_train['mean_episode_return']:.4f}` "
                f"at step `{best_train['step']}`\n"
            )
        if best_eval:
            handle.write(
                f"- Best eval mean episode return: `{best_eval['mean_episode_return']:.4f}` "
                f"at step `{best_eval['step']}`\n"
            )
        handle.write("\n## Train curve (last 10 steps)\n\n")
        handle.write("| step | mean_return | loss | tool_rounds | n_traj |\n")
        handle.write("|---:|---:|---:|---:|---:|\n")
        for row in train_rows[-10:]:
            handle.write(
                f"| {row.get('step')} | {float(row.get('mean_episode_return', 0.0)):.4f} | "
                f"{float(row.get('loss', float('nan'))):.4f} | "
                f"{float(row.get('mean_tool_rounds_per_window', 0.0)):.2f} | "
                f"{int(row.get('n_trajectories', 0))} |\n"
            )

        if eval_rows:
            handle.write("\n## Eval curve\n\n")
            handle.write("| step | mean_return | n_episodes |\n")
            handle.write("|---:|---:|---:|\n")
            for row in eval_rows:
                handle.write(
                    f"| {row.get('step')} | "
                    f"{float(row.get('mean_episode_return', 0.0)):.4f} | "
                    f"{int(row.get('n_trajectories', 0))} |\n"
                )


async def _run_eval(
    *,
    sampling_client: Any,
    cfg: TrainConfig,
    eval_episode_dates: list[str],
    renderer: Any,
    step: int,
    metrics_path: Path,
) -> dict[str, Any]:
    """Run a small held-out eval pass at the current sampler weights."""

    from tinker_cookbook.completers import TinkerTokenCompleter
    from tinker_cookbook.rl.rollouts import do_group_rollout

    from rl.dataset import build_eval_builders

    builders = build_eval_builders(
        episode_dates=eval_episode_dates[: cfg.eval_max_groups],
        renderer=renderer,
        group_size=1,
        max_windows=cfg.max_windows,
        max_tool_rounds_per_window=cfg.max_tool_rounds_per_window,
        max_format_retries_per_window=cfg.max_format_retries_per_window,
        final_profit_bonus_coef=cfg.final_profit_bonus_coef,
        crash_reward=cfg.crash_reward,
        format_validity_bonus=cfg.format_validity_bonus,
        tags=["eval"],
    )
    if not builders:
        return {}

    policy = TinkerTokenCompleter(
        sampling_client=sampling_client,
        max_tokens=cfg.max_tokens_per_turn,
        temperature=cfg.temperature,
    )
    eval_groups: list[Any] = []
    for builder in builders:
        try:
            eval_groups.append(await do_group_rollout(builder, policy))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Eval rollout failed for %s: %s", builder.episode_date, exc)

    summary = _summarize_groups(eval_groups)
    eval_payload = {
        "phase": "eval",
        "step": step,
        **summary,
    }
    _maybe_log_metrics(metrics_path, eval_payload)
    return eval_payload


async def _async_main(cfg: TrainConfig) -> int:
    if not os.getenv("TINKER_API_KEY"):
        raise RuntimeError("TINKER_API_KEY is required.")

    random.seed(cfg.seed)

    log_dir = _ensure_dir(cfg.log_dir)
    metrics_path = log_dir / "metrics.jsonl"
    ckpt_root = _ensure_dir(log_dir / "ckpts")
    config_path = log_dir / "config.json"
    with config_path.open("w", encoding="utf-8") as handle:
        cfg_payload = asdict(cfg)
        cfg_payload["log_dir"] = str(cfg_payload["log_dir"])
        cfg_payload["metrics"] = []
        json.dump(cfg_payload, handle, indent=2)

    import tinker
    from tinker_cookbook import checkpoint_utils, renderers
    from tinker_cookbook.completers import TinkerTokenCompleter
    from tinker_cookbook.rl.data_processing import (
        assemble_training_data,
        compute_advantages,
        remove_constant_reward_groups,
    )
    from tinker_cookbook.rl.rollouts import do_group_rollout
    from tinker_cookbook.tokenizer_utils import get_tokenizer

    from rl.dataset import (
        FashionStoreRLDataset,
        load_episode_dates,
        split_episode_dates,
    )

    tokenizer = get_tokenizer(cfg.base_model)
    renderer = renderers.get_renderer(
        cfg.renderer_name, tokenizer, model_name=cfg.base_model
    )

    service_client = tinker.ServiceClient(base_url=cfg.base_url)

    if cfg.sft_ckpt_path:
        logger.info("Warm-starting RL from SFT checkpoint %s", cfg.sft_ckpt_path)
        training_client = await service_client.create_lora_training_client_async(
            base_model=cfg.base_model,
            rank=cfg.lora_rank,
        )
        await training_client.load_state_async(cfg.sft_ckpt_path)
    else:
        logger.info("Creating fresh LoRA training client (no SFT warm-start).")
        training_client = await service_client.create_lora_training_client_async(
            base_model=cfg.base_model,
            rank=cfg.lora_rank,
        )

    kl_reference_client: Any | None = None
    if cfg.kl_penalty_coef > 0:
        ref_base = cfg.kl_reference_base_model or cfg.base_model
        raw_ref_ckpt = cfg.kl_reference_ckpt_path or cfg.sft_ckpt_path
        ref_ckpt = _as_sampler_weights_url(raw_ref_ckpt) if raw_ref_ckpt else None
        if ref_ckpt and ref_ckpt != raw_ref_ckpt:
            logger.info(
                "Rewriting KL reference checkpoint %s -> %s "
                "(sampling clients require a sampler_weights/ artifact).",
                raw_ref_ckpt,
                ref_ckpt,
            )
        logger.info(
            "Creating KL reference sampling client (base=%s, ckpt=%s, coef=%s).",
            ref_base,
            ref_ckpt,
            cfg.kl_penalty_coef,
        )
        kl_reference_client = await service_client.create_sampling_client_async(
            base_model=ref_base,
            model_path=ref_ckpt,
        )

    all_dates = load_episode_dates()
    train_dates, eval_dates = split_episode_dates(all_dates)
    logger.info(
        "Episode split: %d train, %d eval. First train date %s, eval dates %s.",
        len(train_dates),
        len(eval_dates),
        train_dates[0],
        eval_dates,
    )

    dataset = FashionStoreRLDataset(
        episode_dates=train_dates,
        renderer=renderer,
        batch_size=cfg.batch_size,
        group_size=cfg.group_size,
        max_windows=cfg.max_windows,
        max_tool_rounds_per_window=cfg.max_tool_rounds_per_window,
        max_format_retries_per_window=cfg.max_format_retries_per_window,
        final_profit_bonus_coef=cfg.final_profit_bonus_coef,
        crash_reward=cfg.crash_reward,
        format_validity_bonus=cfg.format_validity_bonus,
        shuffle_seed=cfg.seed,
        tags=["train"],
    )

    incorporate_kl_penalty = None
    if cfg.kl_penalty_coef > 0:
        try:
            from tinker_cookbook.rl.metrics import (
                incorporate_kl_penalty as _incorporate_kl_penalty,
            )

            incorporate_kl_penalty = _incorporate_kl_penalty
        except ImportError:
            logger.warning(
                "Could not import incorporate_kl_penalty; KL penalty will be disabled."
            )
            cfg.kl_penalty_coef = 0.0

    for step in range(cfg.num_steps):
        step_start = time.time()
        sampling_client = (
            await training_client.save_weights_and_get_sampling_client_async()
        )
        policy = TinkerTokenCompleter(
            sampling_client=sampling_client,
            max_tokens=cfg.max_tokens_per_turn,
            temperature=cfg.temperature,
        )

        builders = list(dataset.get_batch(step))
        trajectory_groups: list[Any] = []
        for builder in builders:
            try:
                trajectory_groups.append(await do_group_rollout(builder, policy))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Rollout failed (episode=%s): %s",
                    getattr(builder, "episode_date", "?"),
                    exc,
                )

        summary_pre = _summarize_groups(trajectory_groups)
        n_groups_before = len(trajectory_groups)
        trajectory_groups = remove_constant_reward_groups(trajectory_groups)
        n_groups_after = len(trajectory_groups)
        frac_degenerate = (
            float(n_groups_before - n_groups_after) / float(n_groups_before)
            if n_groups_before
            else 0.0
        )

        loss_value: float | None = None
        n_datums = 0
        train_metrics: dict[str, Any] = {}
        if trajectory_groups:
            advantages = compute_advantages(trajectory_groups)
            data_D, _meta_D = assemble_training_data(trajectory_groups, advantages)

            if (
                cfg.kl_penalty_coef > 0
                and incorporate_kl_penalty is not None
                and kl_reference_client is not None
                and data_D
            ):
                try:
                    kl_metrics = await incorporate_kl_penalty(
                        data_D,
                        kl_reference_client,
                        cfg.kl_penalty_coef,
                        cfg.kl_discount_factor,
                    )
                    train_metrics.update(
                        {f"kl/{k}": float(v) for k, v in (kl_metrics or {}).items()}
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("KL penalty incorporation failed: %s", exc)

            n_datums = len(data_D)
            if data_D:
                stripped = [
                    tinker.Datum(
                        model_input=d.model_input,
                        loss_fn_inputs={
                            k: v for k, v in d.loss_fn_inputs.items() if k != "mask"
                        },
                    )
                    for d in data_D
                ]
                adam_params = tinker.AdamParams(
                    learning_rate=cfg.learning_rate, beta1=0.9, beta2=0.95, eps=1e-8
                )
                fwd_bwd_future = await training_client.forward_backward_async(
                    stripped, loss_fn="importance_sampling"
                )
                optim_future = await training_client.optim_step_async(adam_params)
                fwd_bwd_result = await fwd_bwd_future.result_async()
                optim_result = await optim_future.result_async()
                loss_value = (
                    float(fwd_bwd_result.metrics.get("loss"))
                    if fwd_bwd_result.metrics and "loss" in fwd_bwd_result.metrics
                    else None
                )
                if optim_result and getattr(optim_result, "metrics", None):
                    train_metrics.update(
                        {f"optim/{k}": float(v) for k, v in optim_result.metrics.items()}
                    )

        elapsed = time.time() - step_start
        train_payload = {
            "phase": "train",
            "step": step,
            **summary_pre,
            "frac_degenerate": frac_degenerate,
            "loss": loss_value,
            "n_datums": n_datums,
            "n_groups_before": n_groups_before,
            "n_groups_after": n_groups_after,
            "wall_clock_s": round(elapsed, 2),
            **train_metrics,
        }
        _maybe_log_metrics(metrics_path, train_payload)
        logger.info(
            "step=%d return=%.4f loss=%s n_datums=%d frac_degen=%.2f elapsed=%.1fs",
            step,
            train_payload["mean_episode_return"],
            f"{loss_value:.4f}" if loss_value is not None else "nan",
            n_datums,
            frac_degenerate,
            elapsed,
        )

        if cfg.save_every > 0 and (step + 1) % cfg.save_every == 0:
            ckpt_name = f"ckpt_step_{step:04d}"
            await checkpoint_utils.save_checkpoint_async(
                training_client,
                name=ckpt_name,
                log_path=str(log_dir),
                kind="both",
                loop_state={"step": step},
                ttl_seconds=cfg.ttl_seconds if (step + 1) < cfg.num_steps else None,
            )
            logger.info("Saved checkpoint %s", ckpt_root / ckpt_name)

        if cfg.eval_every > 0 and (step + 1) % cfg.eval_every == 0:
            eval_sampling_client = (
                await training_client.save_weights_and_get_sampling_client_async()
            )
            await _run_eval(
                sampling_client=eval_sampling_client,
                cfg=cfg,
                eval_episode_dates=eval_dates,
                renderer=renderer,
                step=step,
                metrics_path=metrics_path,
            )

        _refresh_curves(metrics_path, log_dir)

    await checkpoint_utils.save_checkpoint_async(
        training_client,
        name="rl_final",
        log_path=str(log_dir),
        kind="both",
        loop_state={"step": cfg.num_steps},
        ttl_seconds=None,
    )
    logger.info("Saved final RL checkpoint as rl_final.")

    _refresh_curves(metrics_path, log_dir)
    _write_summary(log_dir, cfg, metrics_path)

    logger.info("RL training complete. Artifacts under %s", log_dir)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARN)

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    run_id = args.run_id or f"rl_run_{timestamp}"
    log_dir = Path(args.log_dir).expanduser() if args.log_dir else (
        DEFAULT_RUN_ROOT / run_id
    )

    cfg = TrainConfig(
        run_id=run_id,
        log_dir=log_dir,
        base_model=args.base_model,
        renderer_name=args.renderer,
        sft_ckpt_path=args.sft_ckpt_path,
        lora_rank=int(args.lora_rank),
        learning_rate=float(args.learning_rate),
        num_steps=int(args.num_steps),
        batch_size=int(args.batch_size),
        group_size=int(args.group_size),
        max_tokens_per_turn=int(args.max_tokens_per_turn),
        temperature=float(args.temperature),
        max_windows=int(args.max_windows),
        max_tool_rounds_per_window=int(args.max_tool_rounds_per_window),
        max_format_retries_per_window=int(args.max_format_retries_per_window),
        final_profit_bonus_coef=float(args.final_profit_bonus_coef),
        crash_reward=float(args.crash_reward),
        format_validity_bonus=float(args.format_validity_bonus),
        kl_penalty_coef=float(args.kl_penalty_coef),
        kl_discount_factor=float(args.kl_discount_factor),
        kl_reference_base_model=args.kl_reference_base_model,
        kl_reference_ckpt_path=args.kl_reference_ckpt_path,
        save_every=int(args.save_every),
        eval_every=int(args.eval_every),
        seed=int(args.seed),
        base_url=args.base_url,
        ttl_seconds=int(args.ttl_seconds),
        eval_max_groups=int(args.eval_max_groups),
    )

    return asyncio.run(_async_main(cfg))


if __name__ == "__main__":
    raise SystemExit(main())
