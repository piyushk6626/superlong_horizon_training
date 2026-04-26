"""``infrence2``-style inference runner for an RL-trained checkpoint.

Loops the same multi-round OpenAI-style tool dance as :mod:`infrence2` over all
19 episode seeds in ``data/episodes/``, but hits Tinker's OpenAI-compatible
sampler at the trained checkpoint URL instead of GPT-5.4. Per-day Markdown
traces are written under ``logs/rl_inference_<run_id>/<episode_date>/`` and a
top-level ``summary.md`` aggregates per-episode scores so the RL student can be
compared against the GPT-5.4 baseline trace set.

Required env vars:
    TINKER_API_KEY          - used as the OpenAI bearer token.

Optional env vars:
    TINKER_OAI_BASE_URL     - default
        https://tinker.thinkingmachines.dev/services/tinker-prod/oai/api/v1
    TINKER_SAMPLER_MODEL    - tinker:// model path (else use --model)

Usage::

    python -m fashionStoreEnv.rl.inference_rl \\
        --model tinker://...sampler_weights/gpt-oss-120b \\
        --run-id rl_run_01_eval --max-tool-rounds 4
"""

from __future__ import annotations

import argparse
import asyncio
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
from openai import AsyncOpenAI

load_dotenv(PACKAGE_DIR / ".env")

from infranse import (  # noqa: E402
    _action_summary_for_stdout,
    _assistant_message_with_tool_calls,
    _build_action_history_summary,
    _extract_inline_tool_calls,
    _format_observation,
    _message_content_text,
    _openai_tool_definitions,
    _parse_action,
    _sanitize_action_for_observation,
    _tool_call_arguments,
    _tool_call_id,
    _tool_call_name,
    parse_llm_action_json,
)
from infrence2 import (  # noqa: E402
    DailyTraceLogSet,
    LLMRoundTrace,
    LLMTrace,
    ToolCallTrace,
    _build_task_system_prompt,
    _build_user_message,
    _copy_messages,
    _jsonable,
    _message_to_trace_dict,
    _response_usage,
    _safe_task_name,
)
from models import (  # noqa: E402
    FashionstoreenvAction,
    FashionstoreenvObservation,
    NoteOperation,
)
from server.fashionStoreEnv_environment import (  # noqa: E402
    FashionstoreenvEnvironment,
)

logger = logging.getLogger(__name__)

DEFAULT_EPISODE_INDEX = PACKAGE_DIR / "data" / "episodes" / "index.json"
DEFAULT_BASE_URL = (
    "https://tinker.thinkingmachines.dev/services/tinker-prod/oai/api/v1"
)
DEFAULT_LOG_ROOT = PACKAGE_DIR / "logs"
DEFAULT_TASK = {
    "name": "fashion_store_90_day_run",
    "description": (
        "Run the fashion store profitably over 30 decision windows (90 simulated days; "
        "each window commits 3 days)."
    ),
    "max_steps": 30,
    "success_threshold": 0.5,
}


def _load_episode_dates(index_path: Path) -> list[str]:
    if not index_path.exists():
        raise FileNotFoundError(f"Episode index not found at {index_path}.")
    with index_path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    episodes = payload.get("episodes")
    if not isinstance(episodes, list) or not episodes:
        raise ValueError(f"Episode index {index_path} did not list any dates.")
    return [str(date) for date in episodes]


def _execute_tool_in_process(
    env: FashionstoreenvEnvironment,
    tool_name: str,
    arguments: dict[str, Any],
) -> Any:
    name = (tool_name or "").lower()
    if name == "buying_search":
        return env.buying_search(
            query=str(arguments.get("query", "")),
            gender=str(arguments.get("gender", "unisex")),
            limit=int(arguments.get("limit", 10)),
        )
    if name == "social_media":
        return env.social_media(
            days=int(arguments.get("days", 3)),
            mode=str(arguments.get("mode", "compact")),
        )
    if name == "edit_notes":
        operations = [
            NoteOperation(
                operation=item["operation"],
                note_id=item.get("note_id"),
                text=item.get("text"),
            )
            for item in arguments.get("operations", [])
            if isinstance(item, dict)
        ]
        return env.edit_notes(operations)
    raise ValueError(f"Unknown tool call {tool_name!r}.")


async def _execute_tool_call_in_process(
    env: FashionstoreenvEnvironment, tool_call: Any
) -> str:
    tool_name = _tool_call_name(tool_call)
    try:
        result = await asyncio.to_thread(
            _execute_tool_in_process,
            env,
            tool_name,
            _tool_call_arguments(tool_call),
        )
        return json.dumps({"ok": True, "result": _jsonable(result)}, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001 - surface back to model
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


async def _fetch_window_trace(
    *,
    client: AsyncOpenAI,
    model_name: str,
    env: FashionstoreenvEnvironment,
    step: int,
    obs: FashionstoreenvObservation,
    observation_text: str,
    last_reward: float,
    action_history: list[str],
    task_system_prompt: str,
    max_tool_rounds: int,
    request_temperature: float,
    use_response_format_json: bool,
) -> LLMTrace:
    """Drive one decision window's multi-round LLM exchange in-process."""

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": task_system_prompt},
        {
            "role": "user",
            "content": _build_user_message(
                step=step,
                observation_text=observation_text,
                last_reward=last_reward,
                action_history=action_history,
            ),
        },
    ]
    tools = _openai_tool_definitions(obs)
    tool_names = [str((tool.get("function") or {}).get("name") or "") for tool in tools]
    rounds: list[LLMRoundTrace] = []

    for round_number in range(1, max_tool_rounds + 1):
        request_kwargs: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "temperature": request_temperature,
        }
        if use_response_format_json:
            request_kwargs["response_format"] = {"type": "json_object"}
        if tools:
            request_kwargs["tools"] = tools
            request_kwargs["tool_choice"] = "auto"
            request_kwargs["parallel_tool_calls"] = True

        context_snapshot = _copy_messages(messages)
        tool_snapshot = _jsonable(tools)
        response = await client.chat.completions.create(**request_kwargs)
        choice = response.choices[0]
        message = choice.message
        tool_calls = getattr(message, "tool_calls", None) or []
        if not tool_calls:
            tool_calls = _extract_inline_tool_calls(
                _message_content_text(message),
                valid_tool_names=tool_names,
            )
        round_trace = LLMRoundTrace(
            round_number=round_number,
            context_messages=context_snapshot,
            tool_definitions=tool_snapshot,
            assistant_message=_message_to_trace_dict(message, list(tool_calls)),
            finish_reason=getattr(choice, "finish_reason", None),
            response_id=getattr(response, "id", None),
            response_model=getattr(response, "model", None),
            usage=_response_usage(response),
        )
        rounds.append(round_trace)

        if not tool_calls:
            return LLMTrace(final_response=message.content or "", rounds=rounds)

        messages.append(_assistant_message_with_tool_calls(message, list(tool_calls), content=""))
        for tool_call in tool_calls:
            result_json = await _execute_tool_call_in_process(env, tool_call)
            round_trace.tool_calls.append(
                ToolCallTrace(
                    call_id=_tool_call_id(tool_call),
                    name=_tool_call_name(tool_call),
                    arguments=_tool_call_arguments(tool_call),
                    result_json=result_json,
                )
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": _tool_call_id(tool_call),
                    "content": result_json,
                }
            )

    return LLMTrace(final_response="{}", rounds=rounds, exhausted_tool_rounds=True)


async def _run_one_episode(
    *,
    client: AsyncOpenAI,
    model_name: str,
    episode_date: str,
    seed_dir: Path,
    task: dict[str, Any],
    trace_logger: DailyTraceLogSet,
    max_tool_rounds: int,
    temperature: float,
    use_response_format_json: bool,
) -> dict[str, Any]:
    """Run one episode end-to-end, emitting Markdown traces."""

    task_system_prompt = _build_task_system_prompt(task)
    env = FashionstoreenvEnvironment(data_dir=seed_dir)
    obs = env.reset()
    obs_text = _format_observation(obs)
    last_reward = 0.0
    action_history: list[str] = []
    rewards: list[float] = []
    starting_capital = env._capital(env._runtime)
    starting_profit = float(env._runtime["store"]["cumulative_profit_inr"])

    summary = {
        "episode_date": episode_date,
        "windows": 0,
        "total_reward": 0.0,
        "ending_profit_inr": starting_profit,
        "ending_capital_inr": starting_capital,
        "crashed": False,
        "crash_reason": None,
        "score": 0.0,
    }

    for step in range(1, task["max_steps"] + 1):
        if obs.done:
            break

        decision_day = obs.store.day
        observation_text_for_llm = obs_text
        reward_input_to_llm = last_reward

        raw_action: dict[str, Any] = {}
        action = FashionstoreenvAction()
        action_str = ""
        error: str | None = None
        llm_trace = LLMTrace(final_response="", rounds=[])

        try:
            llm_trace = await _fetch_window_trace(
                client=client,
                model_name=model_name,
                env=env,
                step=step,
                obs=obs,
                observation_text=observation_text_for_llm,
                last_reward=last_reward,
                action_history=action_history,
                task_system_prompt=task_system_prompt,
                max_tool_rounds=max_tool_rounds,
                request_temperature=temperature,
                use_response_format_json=use_response_format_json,
            )
            raw_action = parse_llm_action_json(llm_trace.final_response)
            action = _parse_action(raw_action)
            action = _sanitize_action_for_observation(action, obs)
            action_str = _action_summary_for_stdout(raw_action)
        except Exception as exc:  # noqa: BLE001 - log + fall back to no-op
            logger.warning(
                "[%s] step %d parse/LLM error: %s", episode_date, step, exc
            )
            raw_action = {}
            action = FashionstoreenvAction()
            action_str = "(parse failed)"
            error = str(exc)

        submitted_action = _jsonable(action)
        try:
            obs = env.step(action)
        except Exception as exc:  # noqa: BLE001 - inner env validation failure
            logger.warning(
                "[%s] step %d env.step error: %s", episode_date, step, exc
            )
            error = str(exc)
            action = FashionstoreenvAction()
            action_str = "(step failed; submitted pass action)"
            submitted_action = _jsonable(action)
            try:
                obs = env.step(action)
            except Exception as retry_exc:  # noqa: BLE001 - hard env failure
                error = str(retry_exc)
                logger.error(
                    "[%s] step %d pass-step also failed: %s",
                    episode_date,
                    step,
                    retry_exc,
                )
                break

        env_reward = float(obs.reward or 0.0)
        rewards.append(env_reward)
        done = bool(obs.done)
        done_reason = ""
        metadata = obs.metadata or {}
        if isinstance(metadata, dict):
            done_reason = str(metadata.get("done_reason") or "")
        last_reward = env_reward
        obs_text = _format_observation(obs)

        store = obs.store
        summary["windows"] = step
        summary["total_reward"] = float(sum(rewards))
        summary["ending_profit_inr"] = float(store.cumulative_profit_inr)
        summary["ending_capital_inr"] = float(
            store.bank_balance_inr + sum(item.stock_value for item in obs.stock)
        )
        if done and done_reason == "bank_balance_below_zero":
            summary["crashed"] = True
            summary["crash_reason"] = done_reason

        trace_logger.write_day(
            step=step,
            decision_day=decision_day,
            committed_start_day=decision_day,
            committed_end_day=store.day - 1,
            observation_text=observation_text_for_llm,
            reward_input=reward_input_to_llm,
            llm_trace=llm_trace,
            model_action=raw_action,
            submitted_action=submitted_action,
            action_summary=action_str,
            env_reward=env_reward,
            done=done,
            error=error,
            next_obs=obs,
        )
        action_history.append(
            _build_action_history_summary(step, raw_action, env_reward, obs)
        )

        if done:
            break

    score = summary["total_reward"] / float(task["max_steps"]) if task["max_steps"] else 0.0
    summary["score"] = max(0.0, min(1.0, score))
    summary["starting_capital_inr"] = float(starting_capital)
    summary["starting_profit_inr"] = float(starting_profit)
    summary["profit_delta_inr"] = float(
        summary["ending_profit_inr"] - starting_profit
    )

    trace_logger.write_summary(
        steps=summary["windows"],
        score=summary["score"],
        success=summary["score"] >= task["success_threshold"],
        rewards=rewards,
    )
    return summary


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model",
        default=os.getenv("TINKER_SAMPLER_MODEL"),
        help="tinker:// model path for the trained checkpoint. "
        "Falls back to TINKER_SAMPLER_MODEL.",
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("TINKER_OAI_BASE_URL", DEFAULT_BASE_URL),
        help=f"Tinker OpenAI-compatible base URL (default: {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--api-key-env",
        default="TINKER_API_KEY",
        help="Env variable name carrying the OpenAI bearer token (default: TINKER_API_KEY).",
    )
    parser.add_argument(
        "--episode-index",
        default=str(DEFAULT_EPISODE_INDEX),
        help=f"Path to data/episodes/index.json (default: {DEFAULT_EPISODE_INDEX}).",
    )
    parser.add_argument(
        "--episodes",
        default=None,
        help="Comma-separated list of episode dates to evaluate (default: all 19).",
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="Identifier to embed in the log dir name (default: rl_inference_<ts>).",
    )
    parser.add_argument(
        "--logs-out",
        default=None,
        help="Output directory for traces (default: logs/<run_id>/).",
    )
    parser.add_argument("--max-tool-rounds", type=int, default=4)
    parser.add_argument("--max-steps", type=int, default=DEFAULT_TASK["max_steps"])
    parser.add_argument("--temperature", type=float, default=0.7)
    parser.add_argument(
        "--no-json-mode",
        action="store_true",
        help="Disable response_format=json_object (some Tinker samplers do not support it).",
    )
    return parser


async def _main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    api_key = os.getenv(args.api_key_env)
    if not api_key:
        raise RuntimeError(f"Missing API key in env var {args.api_key_env}.")

    model_name = args.model
    if not model_name:
        raise RuntimeError(
            "--model is required (or set TINKER_SAMPLER_MODEL). "
            "Pass the tinker:// path emitted by your training run."
        )

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARN)

    client = AsyncOpenAI(api_key=api_key, base_url=args.base_url)

    all_dates = _load_episode_dates(Path(args.episode_index))
    if args.episodes:
        requested = {date.strip() for date in args.episodes.split(",") if date.strip()}
        episode_dates = [date for date in all_dates if date in requested]
        missing = requested - set(episode_dates)
        if missing:
            raise ValueError(f"Unknown episode dates requested: {sorted(missing)}.")
    else:
        episode_dates = list(all_dates)

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    run_id = args.run_id or f"rl_inference_{timestamp}"
    logs_root = (
        Path(args.logs_out).expanduser()
        if args.logs_out
        else DEFAULT_LOG_ROOT / run_id
    )
    _ensure_dir(logs_root)

    task = dict(DEFAULT_TASK)
    task["max_steps"] = int(args.max_steps)
    safe_task_name = _safe_task_name(task["name"])

    summaries: list[dict[str, Any]] = []
    logger.info("Inference target: model=%s base_url=%s", model_name, args.base_url)
    logger.info("Episodes: %s (logs=%s)", episode_dates, logs_root)

    for episode_date in episode_dates:
        seed_dir = Path(args.episode_index).parent / episode_date
        if not seed_dir.exists():
            raise FileNotFoundError(f"Missing episode seed dir {seed_dir}.")
        episode_log_dir = _ensure_dir(logs_root / episode_date)
        trace_logger = DailyTraceLogSet(
            episode_log_dir / f"{safe_task_name}_rl_inference",
            task=task["name"],
            model=model_name,
        )
        logger.info("=== Episode %s (seed=%s) ===", episode_date, seed_dir)
        start = time.time()
        try:
            summary = await _run_one_episode(
                client=client,
                model_name=model_name,
                episode_date=episode_date,
                seed_dir=seed_dir,
                task=task,
                trace_logger=trace_logger,
                max_tool_rounds=int(args.max_tool_rounds),
                temperature=float(args.temperature),
                use_response_format_json=not args.no_json_mode,
            )
        except Exception as exc:  # noqa: BLE001 - keep the runner alive
            logger.exception("Episode %s failed: %s", episode_date, exc)
            summary = {
                "episode_date": episode_date,
                "windows": 0,
                "total_reward": 0.0,
                "score": 0.0,
                "ending_profit_inr": 0.0,
                "ending_capital_inr": 0.0,
                "crashed": True,
                "crash_reason": f"runner_error: {exc}",
                "starting_capital_inr": 0.0,
                "starting_profit_inr": 0.0,
                "profit_delta_inr": 0.0,
            }
        elapsed = time.time() - start
        summary["elapsed_s"] = round(elapsed, 1)
        summaries.append(summary)
        logger.info(
            "%s: windows=%d score=%.4f crashed=%s elapsed=%.1fs",
            episode_date,
            summary.get("windows", 0),
            summary.get("score", 0.0),
            summary.get("crashed", False),
            elapsed,
        )

    summary_path = logs_root / "summary.md"
    with summary_path.open("w", encoding="utf-8") as handle:
        handle.write(f"# RL Inference Summary (`{run_id}`)\n\n")
        handle.write(f"- Model: `{model_name}`\n")
        handle.write(f"- Base URL: `{args.base_url}`\n")
        handle.write(f"- Episodes: {len(summaries)}\n")
        if summaries:
            mean_score = sum(s["score"] for s in summaries) / len(summaries)
            mean_profit = sum(s["profit_delta_inr"] for s in summaries) / len(summaries)
            handle.write(f"- Mean score: {mean_score:.4f}\n")
            handle.write(f"- Mean profit delta: {mean_profit:,.0f}\n")
        handle.write(
            f"- Crashed episodes: {sum(1 for s in summaries if s['crashed'])}\n\n"
        )
        handle.write(
            "| Episode | Windows | Score | Total Reward | Profit Δ (₹) | Crashed | Elapsed (s) |\n"
        )
        handle.write("|---|---:|---:|---:|---:|:---:|---:|\n")
        for s in summaries:
            handle.write(
                f"| {s['episode_date']} | {s.get('windows', 0)} | "
                f"{s.get('score', 0.0):.4f} | {s.get('total_reward', 0.0):.4f} | "
                f"{s.get('profit_delta_inr', 0.0):,.0f} | "
                f"{'yes' if s.get('crashed') else 'no'} | "
                f"{s.get('elapsed_s', 0):.1f} |\n"
            )

    summary_jsonl = logs_root / "summaries.jsonl"
    with summary_jsonl.open("w", encoding="utf-8") as handle:
        for s in summaries:
            handle.write(json.dumps(s, ensure_ascii=False) + "\n")

    logger.info("Wrote %d episode summaries to %s", len(summaries), summary_path)
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_main()))


if __name__ == "__main__":
    main()
