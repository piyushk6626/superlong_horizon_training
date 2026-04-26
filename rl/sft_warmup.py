"""Supervised fine-tuning warm-start for the Fashion Store RL pipeline.

Reads one or more JSONL files produced by ``scripts/collect_sft_traces.py``,
drops rows whose ``_meta.parse_error`` is set (env-side parse failures), drops
the bottom-percentile windows by env reward (default P30), converts the
remaining multi-round OpenAI-style chat stacks into ``tinker.Datum`` objects via
the ``gpt_oss_high_reasoning`` renderer, and runs a single-epoch LoRA (rank 32)
SFT loop against the configured base model (default ``openai/gpt-oss-120b:peft:131072``).

Outputs:
    - ``<log_dir>/metrics.jsonl``: per-step train metrics (NLL, lr, num_tokens, ...).
    - ``<log_dir>/checkpoints.jsonl``: Tinker-native checkpoint registry.
    - ``<log_dir>/loss_curve.png``: matplotlib plot of ``train_mean_nll`` vs step.
    - ``<log_dir>/filtered_dataset.jsonl``: post-filter SFT dataset (debug aid).
    - Final checkpoint registered with name ``sft_warmup`` for the RL trainer.

Usage::

    TINKER_API_KEY=... python -m fashionStoreEnv.rl.sft_warmup \\
        --jsonl-path fashionStoreEnv/data/sft/sft_traces.jsonl \\
                     fashionStoreEnv/data/sft/sft_traces_0.jsonl \\
        --log-dir fashionStoreEnv/logs/sft_warmup_<ts> \\
        --sft-reward-floor-percentile 50
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PACKAGE_DIR = Path(__file__).resolve().parents[1]
if str(PACKAGE_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGE_DIR))

from dotenv import load_dotenv

load_dotenv(PACKAGE_DIR / ".env")

logger = logging.getLogger(__name__)

DEFAULT_JSONL = PACKAGE_DIR / "data" / "sft" / "sft_traces.jsonl"
DEFAULT_BASE_MODEL = "openai/gpt-oss-120b:peft:131072"
DEFAULT_RENDERER = "gpt_oss_high_reasoning"
SFT_CHECKPOINT_NAME = "sft_warmup"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--jsonl-path",
        nargs="+",
        default=[str(DEFAULT_JSONL)],
        help=(
            "One or more JSONL files with multi-round SFT traces. Rows from all "
            f"files are concatenated before filtering (default: {DEFAULT_JSONL})."
        ),
    )
    parser.add_argument(
        "--drop-parse-errors",
        dest="drop_parse_errors",
        action="store_true",
        default=True,
        help=(
            "Drop rows whose '_meta.parse_error' is non-null before reward filtering. "
            "Enabled by default."
        ),
    )
    parser.add_argument(
        "--keep-parse-errors",
        dest="drop_parse_errors",
        action="store_false",
        help="Disable the parse_error filter and keep all rows.",
    )
    parser.add_argument(
        "--log-dir",
        default=None,
        help="Directory for metrics, checkpoints, and PNG plot. Default: logs/sft_warmup_<ts>/.",
    )
    parser.add_argument(
        "--base-model",
        default=DEFAULT_BASE_MODEL,
        help=f"Tinker base model identifier (default: {DEFAULT_BASE_MODEL}).",
    )
    parser.add_argument(
        "--renderer",
        default=DEFAULT_RENDERER,
        help=f"Tinker renderer name (default: {DEFAULT_RENDERER}).",
    )
    parser.add_argument(
        "--lora-rank",
        type=int,
        default=32,
        help="LoRA adapter rank (default: 32).",
    )
    parser.add_argument(
        "--learning-rate",
        type=float,
        default=1e-4,
        help="Peak learning rate for SFT (default: 1e-4).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=8,
        help="SFT batch size (default: 8).",
    )
    parser.add_argument(
        "--max-length",
        type=int,
        default=24576,
        help="Per-example token cap (default: 24576).",
    )
    parser.add_argument(
        "--num-epochs",
        type=int,
        default=1,
        help="Number of passes over the filtered dataset (default: 1).",
    )
    parser.add_argument(
        "--save-every",
        type=int,
        default=20,
        help="Periodic checkpoint cadence in steps (default: 20).",
    )
    parser.add_argument(
        "--sft-reward-floor-percentile",
        type=float,
        default=30.0,
        help=(
            "Drop the lowest N percent of windows by env_reward before SFT. "
            "Default 30 (drop bottom 30%%). Pass 0 to keep everything."
        ),
    )
    parser.add_argument(
        "--shuffle-seed",
        type=int,
        default=0,
        help="Shuffle seed for dataset ordering (default: 0).",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Override TINKER_BASE_URL when constructing tinker.ServiceClient.",
    )
    parser.add_argument(
        "--ttl-seconds",
        type=int,
        default=604800,
        help="TTL (seconds) for periodic checkpoints (default: 7 days).",
    )
    return parser


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise FileNotFoundError(f"SFT JSONL not found at {path}.")
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                rows.append(json.loads(stripped))
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSON on {path}:{line_no}: {exc}"
                ) from exc
    if not rows:
        raise ValueError(f"SFT JSONL at {path} is empty.")
    return rows


def _load_jsonl_many(paths: list[Path]) -> tuple[list[dict[str, Any]], list[tuple[Path, int]]]:
    """Load and concatenate rows from multiple JSONL paths.

    Returns the combined rows plus a per-file ``(path, n_rows)`` tally.
    """

    if not paths:
        raise ValueError("At least one --jsonl-path is required.")

    combined: list[dict[str, Any]] = []
    per_file: list[tuple[Path, int]] = []
    for path in paths:
        rows = _load_jsonl(path)
        combined.extend(rows)
        per_file.append((path, len(rows)))
    return combined, per_file


def _drop_parse_error_rows(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Drop rows whose ``_meta.parse_error`` is truthy.

    Returns the kept rows and the number of dropped rows.
    """

    kept = [row for row in rows if not (row.get("_meta") or {}).get("parse_error")]
    return kept, len(rows) - len(kept)


def _filter_by_reward_percentile(
    rows: list[dict[str, Any]],
    percentile: float,
) -> tuple[list[dict[str, Any]], float]:
    """Drop the lowest ``percentile`` % of rows by ``_meta.env_reward``."""

    if percentile <= 0:
        return rows, float("-inf")

    rewards = sorted(float(row["_meta"]["env_reward"]) for row in rows)
    cutoff_idx = max(0, min(len(rewards) - 1, int(len(rewards) * percentile / 100.0)))
    cutoff_value = rewards[cutoff_idx]
    kept = [row for row in rows if float(row["_meta"]["env_reward"]) >= cutoff_value]
    return kept, cutoff_value


def _to_renderer_messages(openai_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert OpenAI-style chat dicts into renderer.Message-compatible dicts.

    The Tinker renderer Message TypedDict accepts:
      - ``role``: ``system`` | ``user`` | ``assistant`` | ``tool`` | ``developer``
      - ``content``: ``str`` (renderer wraps text into TextPart) or list of parts.
      - ``tool_calls``: list of ``ToolCall`` objects (NOT OpenAI dicts).
      - ``tool_call_id`` / ``name`` for tool results (GptOss requires ``name``).
    """

    from tinker_cookbook.renderers import ToolCall

    converted: list[dict[str, Any]] = []
    tool_call_id_to_name: dict[str, str] = {}

    for message in openai_messages:
        role = message.get("role")
        if role not in {"system", "user", "assistant", "tool", "developer"}:
            raise ValueError(f"Unsupported role {role!r} in SFT trace.")

        if role == "tool":
            tool_call_id = message.get("tool_call_id") or ""
            tool_name = message.get("name") or tool_call_id_to_name.get(tool_call_id, "unknown")
            converted.append(
                {
                    "role": "tool",
                    "content": str(message.get("content") or ""),
                    "name": tool_name,
                    "tool_call_id": tool_call_id,
                }
            )
            continue

        if role == "assistant":
            tool_calls_payload = message.get("tool_calls") or []
            tool_calls: list[ToolCall] = []
            for tc in tool_calls_payload:
                fn = (tc or {}).get("function") or {}
                name = str(fn.get("name") or "")
                arguments = fn.get("arguments")
                if isinstance(arguments, dict):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                arguments_str = str(arguments or "{}")
                tc_id = str(tc.get("id") or "") or None
                if tc_id:
                    tool_call_id_to_name[tc_id] = name
                tool_calls.append(
                    ToolCall(
                        id=tc_id,
                        function=ToolCall.FunctionBody(name=name, arguments=arguments_str),
                    )
                )
            entry: dict[str, Any] = {
                "role": "assistant",
                "content": str(message.get("content") or ""),
            }
            if tool_calls:
                entry["tool_calls"] = tool_calls
            converted.append(entry)
            continue

        converted.append({"role": role, "content": str(message.get("content") or "")})

    return converted


def _write_filtered_dataset(rows: list[dict[str, Any]], path: Path) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _plot_loss_curve(metrics_path: Path, png_path: Path) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:  # pragma: no cover - matplotlib optional
        logger.warning("matplotlib not installed; skipping loss curve plot.")
        return

    if not metrics_path.exists():
        logger.warning("metrics file %s missing; skipping plot.", metrics_path)
        return

    steps: list[int] = []
    nlls: list[float] = []
    with metrics_path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "train_mean_nll" not in payload:
                continue
            steps.append(int(payload.get("step") or len(steps)))
            nlls.append(float(payload["train_mean_nll"]))

    if not steps:
        logger.warning("No train_mean_nll entries in %s; skipping plot.", metrics_path)
        return

    fig, ax = plt.subplots(figsize=(8, 5))
    ax.plot(steps, nlls, marker="o", linewidth=1.5)
    ax.set_xlabel("Training step")
    ax.set_ylabel("Train mean NLL")
    ax.set_title("SFT Warmup Loss Curve")
    ax.grid(True, linestyle="--", alpha=0.4)
    fig.tight_layout()
    fig.savefig(png_path, dpi=150)
    plt.close(fig)
    logger.info("Wrote loss curve to %s", png_path)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not os.getenv("TINKER_API_KEY"):
        raise RuntimeError(
            "TINKER_API_KEY is required to run SFT against the Tinker service."
        )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARN)

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_dir = Path(args.log_dir).expanduser() if args.log_dir else (
        PACKAGE_DIR / "logs" / f"sft_warmup_{timestamp}"
    )
    _ensure_dir(log_dir)
    metrics_path = log_dir / "metrics.jsonl"
    filtered_dataset_path = log_dir / "filtered_dataset.jsonl"
    loss_curve_path = log_dir / "loss_curve.png"

    jsonl_paths = [Path(p).expanduser() for p in args.jsonl_path]
    rows, per_file_counts = _load_jsonl_many(jsonl_paths)
    for path, n_rows in per_file_counts:
        logger.info("Loaded %d raw windows from %s", n_rows, path)
    logger.info("Combined raw window count: %d (across %d file(s)).", len(rows), len(jsonl_paths))

    n_parse_errors_dropped = 0
    if args.drop_parse_errors:
        rows, n_parse_errors_dropped = _drop_parse_error_rows(rows)
        logger.info(
            "Dropped %d row(s) with non-null _meta.parse_error; %d remain.",
            n_parse_errors_dropped,
            len(rows),
        )
    else:
        logger.info("Skipping parse_error filter (--keep-parse-errors).")

    if not rows:
        raise RuntimeError("All rows were filtered out before reward gating; nothing to train on.")

    kept, cutoff = _filter_by_reward_percentile(rows, args.sft_reward_floor_percentile)
    dropped = len(rows) - len(kept)
    logger.info(
        "Kept %d / %d windows after dropping bottom %.1f%% by env_reward (cutoff >= %.4f).",
        len(kept),
        len(rows),
        args.sft_reward_floor_percentile,
        cutoff,
    )
    if not kept:
        raise RuntimeError("Reward percentile filter dropped every row; lower the threshold.")

    _write_filtered_dataset(kept, filtered_dataset_path)
    logger.info("Filtered dataset persisted to %s (debug aid).", filtered_dataset_path)

    import tinker
    from tinker_cookbook import checkpoint_utils, renderers
    from tinker_cookbook.supervised.common import compute_mean_nll
    from tinker_cookbook.supervised.data import conversation_to_datum
    from tinker_cookbook.tokenizer_utils import get_tokenizer
    from tinker_cookbook.utils import ml_log

    tokenizer = get_tokenizer(args.base_model)
    renderer = renderers.get_renderer(args.renderer, tokenizer, model_name=args.base_model)
    train_on_what = renderers.TrainOnWhat.ALL_ASSISTANT_MESSAGES

    converted_examples: list[list[dict[str, Any]]] = []
    skipped = 0
    for row in kept:
        try:
            converted_examples.append(_to_renderer_messages(row["messages"]))
        except Exception as exc:  # noqa: BLE001 - log + skip malformed traces
            skipped += 1
            logger.warning("Skipping malformed window (%s): %s", row.get("_meta"), exc)
    logger.info("Prepared %d renderer-ready examples (skipped %d).", len(converted_examples), skipped)
    if not converted_examples:
        raise RuntimeError("No usable SFT examples after conversion.")

    import random

    rng = random.Random(args.shuffle_seed)
    rng.shuffle(converted_examples)

    n_examples = len(converted_examples)
    batch_size = max(1, int(args.batch_size))
    n_batches_per_epoch = max(1, n_examples // batch_size)
    total_steps = n_batches_per_epoch * max(1, int(args.num_epochs))
    logger.info(
        "SFT plan: %d examples, %d batches/epoch, %d epochs => %d steps.",
        n_examples,
        n_batches_per_epoch,
        args.num_epochs,
        total_steps,
    )

    ml_logger = ml_log.setup_logging(
        log_dir=str(log_dir),
        wandb_project=None,
        wandb_name=None,
        config={
            "base_model": args.base_model,
            "renderer": args.renderer,
            "lora_rank": args.lora_rank,
            "learning_rate": args.learning_rate,
            "batch_size": batch_size,
            "max_length": args.max_length,
            "num_epochs": args.num_epochs,
            "sft_reward_floor_percentile": args.sft_reward_floor_percentile,
            "drop_parse_errors": bool(args.drop_parse_errors),
            "jsonl_paths": [str(p) for p in jsonl_paths],
            "per_file_counts": [
                {"path": str(p), "n_rows": n} for p, n in per_file_counts
            ],
            "n_parse_errors_dropped": n_parse_errors_dropped,
            "n_raw_rows": sum(n for _, n in per_file_counts),
            "n_after_parse_error_filter": len(rows),
            "n_kept_rows": len(kept),
            "n_dropped_rows": dropped,
            "cutoff_env_reward": cutoff,
            "n_examples": n_examples,
            "total_steps": total_steps,
        },
        do_configure_logging_module=False,
    )

    service_client = tinker.ServiceClient(base_url=args.base_url)
    resume_info = checkpoint_utils.get_last_checkpoint(str(log_dir))
    if resume_info:
        training_client = service_client.create_training_client_from_state_with_optimizer(
            resume_info.state_path
        )
        start_step = int(getattr(resume_info, "batch", 0))
        logger.info("Resuming SFT from step %d via %s", start_step, resume_info.state_path)
    else:
        training_client = service_client.create_lora_training_client(
            base_model=args.base_model, rank=int(args.lora_rank)
        )
        start_step = 0

    global_step = start_step
    for epoch in range(int(args.num_epochs)):
        if epoch > 0:
            rng.shuffle(converted_examples)

        for batch_idx in range(n_batches_per_epoch):
            if global_step < start_step:
                global_step += 1
                continue

            step_start = time.time()
            metrics: dict[str, Any] = {"epoch": epoch, "batch_idx": batch_idx}

            if args.save_every > 0 and global_step > 0 and global_step % args.save_every == 0:
                checkpoint_utils.save_checkpoint(
                    training_client=training_client,
                    name=f"{global_step:06d}",
                    log_path=str(log_dir),
                    kind="state",
                    loop_state={"step": global_step, "epoch": epoch, "batch": batch_idx},
                    ttl_seconds=int(args.ttl_seconds),
                )
                logger.info("Saved periodic checkpoint at step %d.", global_step)

            lr_mult = max(0.0, 1.0 - global_step / max(1, total_steps))
            current_lr = float(args.learning_rate) * lr_mult
            adam_params = tinker.AdamParams(
                learning_rate=current_lr, beta1=0.9, beta2=0.95, eps=1e-8
            )

            batch_rows = converted_examples[
                batch_idx * batch_size : (batch_idx + 1) * batch_size
            ]
            batch = [
                conversation_to_datum(
                    messages,
                    renderer,
                    int(args.max_length),
                    train_on_what,
                )
                for messages in batch_rows
            ]

            fwd_bwd_future = training_client.forward_backward(batch, loss_fn="cross_entropy")
            optim_future = training_client.optim_step(adam_params)
            fwd_bwd_result = fwd_bwd_future.result()
            optim_result = optim_future.result()

            if optim_result.metrics:
                metrics.update(optim_result.metrics)

            train_logprobs = [x["logprobs"] for x in fwd_bwd_result.loss_fn_outputs]
            train_weights = [d.loss_fn_inputs["weights"] for d in batch]
            train_nll = compute_mean_nll(train_logprobs, train_weights)

            metrics.update(
                num_sequences=len(batch),
                num_tokens=sum(d.model_input.length for d in batch),
                learning_rate=current_lr,
                train_mean_nll=train_nll,
                progress=global_step / max(1, total_steps),
                time_total=time.time() - step_start,
            )
            ml_logger.log_metrics(metrics=metrics, step=global_step)
            logger.info(
                "step=%d epoch=%d batch=%d nll=%.4f lr=%.2e tokens=%d",
                global_step,
                epoch,
                batch_idx,
                train_nll,
                current_lr,
                metrics["num_tokens"],
            )
            global_step += 1

    checkpoint_utils.save_checkpoint(
        training_client=training_client,
        name=SFT_CHECKPOINT_NAME,
        log_path=str(log_dir),
        kind="both",
        loop_state={"step": global_step, "epoch": int(args.num_epochs), "batch": 0},
        ttl_seconds=None,
    )
    logger.info("Saved final SFT checkpoint as %s.", SFT_CHECKPOINT_NAME)

    ml_logger.close()
    _plot_loss_curve(metrics_path, loss_curve_path)
    logger.info("SFT warmup complete. Artifacts under %s", log_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
