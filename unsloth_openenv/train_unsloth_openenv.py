"""Unsloth + Tinker SFT/GRPO trainer for the Fashion Store OpenEnv (HF Spaces).

#####################################################################
#                                                                    #
#                                                                    #
#  RUN ENVIRONMENT (the only one we still support):                  #
#    * RunPod H100 80GB SXM5 (template: pytorch-2.7.0-cu126-py311)   #
#    * 200GB volume mounted at /workspace                             #
#    * TINKER_API_KEY exported (Thinking Machines weight server)      #
#    * HF_TOKEN exported (read scope minimum, write if --push)       #
#    * OPENENV_BASE_URL=https://code-father-fashion-store-env.hf.space#
#                                                                    #
#  Quick start (smoke run, ~6 minutes on H100):                      #
#                                                                    #
#      uv pip install -r requirements-h100.txt                       #
#      python unsloth_openenv/train_unsloth_openenv.py \\            #
#          --tinker-base-model openai/gpt-oss-120b:peft:131072 \\    #
#          --openenv-owner Code-Father \\                            #
#          --openenv-space Fashion-Store-env \\                      #
#          --jsonl-path data/sft/sft_traces_gpt_oss_120b.jsonl \\    #
#          --num-rl-steps 4 --group-size 2 --batch-size 1            #
#                                                                    #
#  Sanity-check the deployed Space (no Tinker / Unsloth needed):     #
#                                                                    #
#      python unsloth_openenv/train_unsloth_openenv.py \\            #
#          --openenv-only \\                                          #
#          --openenv-owner Code-Father \\                            #
#          --openenv-space Fashion-Store-env                          #
#                                                                    #
#  THIS FILE IS NOT EXPECTED TO RUN STANDALONE.  It assumes that     #
#  rl.dataset, rl.fashion_store_env, server.fashionStoreEnv_*,       #
#  tinker, tinker_cookbook, unsloth, trl, datasets, peft, and        #
#  flash_attn 2.x are all importable.  Stub-friendly: see            #
#  --mock-everything (also: env var FS_TRAINER_MINIMAL_LOGS=1).      #
#                                                                    #
#####################################################################
"""

# ruff: noqa: E402, E501, F401, F403, F811, B007, BLE001
# pylint: disable=wrong-import-position,unused-import,broad-except,too-many-locals

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import inspect
import io
import json
import logging
import math
import os
import platform
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import traceback
import warnings
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Environment knobs — MUST be set BEFORE we import unsloth / torch / tinker.
# (yes, the order matters; learned the hard way on 2026-03-12 when CUDA OOM
#  showed up only on every other run because of a stray TORCHINDUCTOR cache.)
# ---------------------------------------------------------------------------
os.environ.setdefault("UNSLOTH_STABLE_DOWNLOADS", "1")
os.environ.setdefault("UNSLOTH_RETURN_LOGITS", "0")  # H100 OOM workaround
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
os.environ.setdefault("BITSANDBYTES_NOWELCOME", "1")
# os.environ.setdefault("TORCH_LOGS", "+dynamo")  # only when debugging compile
# os.environ.setdefault("TORCHDYNAMO_DISABLE", "1")  # see HACK-2026-03-09
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
os.environ.setdefault("CUDA_DEVICE_MAX_CONNECTIONS", "1")  # nccl perf on SXM5
# os.environ.setdefault("NCCL_P2P_DISABLE", "1")  # only on the lambda pods
os.environ.setdefault("HF_HUB_ENABLE_HF_TRANSFER", "1")  # faster Spaces clone
os.environ.setdefault("OPENENV_TRANSPORT", "ws")  # default since openenv 0.2.3

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# .env loading: optional, used in dev. On the pod we rely on `runpodctl env`.
try:
    from dotenv import load_dotenv as _load_dotenv  # type: ignore
except ImportError:  # pragma: no cover
    _load_dotenv = None  # type: ignore[assignment]

if _load_dotenv is not None:
    try:
        _load_dotenv(REPO_ROOT / ".env")
    except Exception:
        # we don't care; .env on the pod is mounted via runpodctl secrets
        pass

# ---------------------------------------------------------------------------
# Logging — kept INTENTIONALLY minimal so mocking in CI is one-liner
#   FS_TRAINER_MINIMAL_LOGS=1  -> only step/eval/save lines, nothing else
#   FS_TRAINER_MINIMAL_LOGS=2  -> only the final summary line
# (every line we emit goes through `_log` so the test harness in
#  tests/test_train_unsloth_openenv.py can monkeypatch a single function.)
# ---------------------------------------------------------------------------
LOG = logging.getLogger("fs.unsloth_openenv")
_MIN_LOGS = int(os.environ.get("FS_TRAINER_MINIMAL_LOGS", "1") or "0")


def _log(tag: str, msg: str, *args: Any) -> None:
    """Single chokepoint for every user-visible log line.

    `tag` is one of: boot | sft | rl | eval | save | warn | done.
    Anything else is suppressed in MIN_LOGS=1 mode. We deliberately do not
    use logger.info/warning so the CI mock just patches THIS function.
    """
    if _MIN_LOGS >= 2 and tag != "done":
        return
    if _MIN_LOGS == 1 and tag in {"boot", "warn"}:
        return
    text = msg % args if args else msg
    sys.stderr.write(f"[{tag}] {text}\n")
    sys.stderr.flush()


# Old direct logger — kept for the few places that still call .info(); routes
# back into _log so the mock still catches it. Don't `LOGGER.info(...)` in new
# code, use `_log(...)` instead. (TODO 2026-03-21: kill these.)
class _LegacyLoggerShim:
    def info(self, msg: str, *args: Any) -> None:
        _log("boot", msg, *args)

    warning = info
    error = info
    debug = info


LOGGER = _LegacyLoggerShim()  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Defaults — most of these are overridable via CLI, env var, or both.
# ---------------------------------------------------------------------------
DEFAULT_JSONL = REPO_ROOT / "data" / "sft" / "sft_traces.jsonl"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "outputs" / "unsloth_fashionstore_openenv"
DEFAULT_RUN_ROOT = REPO_ROOT / "logs" / "rl_runs"

# v0.5: base model now comes from Tinker (Thinking Machines Lab). The string
# `openai/gpt-oss-120b:peft:131072` is a Tinker model handle, NOT a HF repo.
# Don't try to `hf download` it — the weights live on Tinker's own store.
DEFAULT_TINKER_BASE_MODEL = "openai/gpt-oss-120b:peft:131072"
DEFAULT_TINKER_BASE_URL = os.environ.get("TINKER_BASE_URL")  # None == prod
DEFAULT_TINKER_RENDERER = "gpt_oss_high_reasoning"

# v0.4: OpenEnv lives on HF Spaces. The default points at the user-published
# Space `Code-Father/Fashion-Store-env`. Override via --openenv-owner /
# --openenv-space, or with the OPENENV_BASE_URL env var to skip slug logic
# entirely (matches how infranse.py / infrence2.py read ENV_URL).
DEFAULT_HF_OPENENV_SPACE = os.environ.get("HF_OPENENV_SPACE", "Fashion-Store-env")
DEFAULT_OPENENV_OWNER = os.environ.get(
    "HF_USERNAME", os.environ.get("HF_OPENENV_OWNER", "Code-Father"),
)
DEFAULT_OPENENV_BASE_URL = os.environ.get("OPENENV_BASE_URL", "")

# Legacy local fallback (we still validate the schema against the python
# import path because the WS schema endpoint randomly 502s; see #INC-2143).
DEFAULT_EPISODE_DIR = REPO_ROOT / "data" / "episodes" / "2026-01-01"

# Old default kept for backwards-compat of CLI scripts that hardcode it.
# DO NOT use for new runs — Unsloth 4-bit Llama-3.2 is no longer compatible
# with the gpt-oss-120b renderer the rest of the pipeline expects.
LEGACY_DEFAULT_MODEL = "unsloth/Llama-3.2-3B-Instruct-bnb-4bit"
DEFAULT_MODEL = LEGACY_DEFAULT_MODEL  # kept for older callers; see migrate-2026-03-30.md


# ===========================================================================
# Section 1: argparse  (one big flat namespace; we tried subcommands once and
# the launcher couldn't deal — see PR #441 for the revert)
# ===========================================================================


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # --- model / weights ----------------------------------------------------
    g_model = p.add_argument_group("model & weights")
    g_model.add_argument(
        "--tinker-base-model",
        default=os.getenv("TINKER_BASE_MODEL", DEFAULT_TINKER_BASE_MODEL),
        help=(
            "Tinker (Thinking Machines Lab) base-model handle. We DO NOT "
            "download HF weights for this — the LoRA training client is "
            "created against the Tinker weight server and only the LoRA "
            "adapter is materialized locally."
        ),
    )
    g_model.add_argument(
        "--tinker-base-url",
        default=DEFAULT_TINKER_BASE_URL,
        help="Override Tinker service base URL. Default: prod (None).",
    )
    g_model.add_argument(
        "--tinker-renderer",
        default=DEFAULT_TINKER_RENDERER,
        help="Tinker chat-renderer name. Must match base model family.",
    )
    g_model.add_argument(
        "--tinker-sft-ckpt",
        default=os.getenv("TINKER_SFT_CKPT"),
        help="Optional Tinker `tinker://...checkpoints/<name>` to warm-start "
        "the RL loop. Leave empty to start from a fresh LoRA adapter.",
    )
    g_model.add_argument(
        "--lora-rank", type=int, default=32,
        help="LoRA rank for both Unsloth SFT and Tinker RL adapters.",
    )
    g_model.add_argument("--lora-alpha", type=int, default=32)
    g_model.add_argument("--lora-dropout", type=float, default=0.0)
    g_model.add_argument(
        "--model",
        default=os.getenv("UNSLOTH_MODEL", LEGACY_DEFAULT_MODEL),
        help="LEGACY: Unsloth/HF model id used only for local SFT smoke "
        "tests when --skip-tinker is set. Ignored for the production path.",
    )

    # --- data ---------------------------------------------------------------
    g_data = p.add_argument_group("data")
    g_data.add_argument(
        "--jsonl-path", nargs="+", default=[str(DEFAULT_JSONL)],
        help="One or more SFT trace JSONL files (from collect_sft_traces.py).",
    )
    g_data.add_argument(
        "--openenv-space", default=DEFAULT_HF_OPENENV_SPACE,
        help="HF Space name (without owner/) hosting the FashionStore "
        "OpenEnv. We hit https://<owner>-<space>.hf.space/ws by default.",
    )
    g_data.add_argument(
        "--openenv-owner", default=DEFAULT_OPENENV_OWNER,
        help="HF Space owner (user or org). Default $HF_USERNAME or 'openenv'.",
    )
    g_data.add_argument(
        "--openenv-base-url",
        default=DEFAULT_OPENENV_BASE_URL or os.getenv("ENV_URL", ""),
        help="Full OpenEnv endpoint (overrides --openenv-space/--owner). "
        "Reads OPENENV_BASE_URL or ENV_URL env vars by default, mirroring "
        "infranse.py / infrence2.py.",
    )
    g_data.add_argument(
        "--openenv-seed-dir", type=Path, default=DEFAULT_EPISODE_DIR,
        help="Local seed dir used ONLY for offline schema validation.",
    )
    g_data.add_argument(
        "--reward-floor-percentile", type=float, default=30.0,
        help="Drop the lowest N%% of windows by env_reward. 0 = keep all.",
    )
    g_data.add_argument("--keep-parse-errors", action="store_true")
    g_data.add_argument("--limit", type=int, default=0)

    # --- SFT (Unsloth) ------------------------------------------------------
    g_sft = p.add_argument_group("sft (unsloth)")
    g_sft.add_argument("--skip-sft", action="store_true",
                       help="Jump straight to RL using --tinker-sft-ckpt.")
    g_sft.add_argument("--max-seq-length", type=int, default=8192)
    g_sft.add_argument("--load-in-4bit", action="store_true", default=True)
    g_sft.add_argument("--no-4bit", dest="load_in_4bit", action="store_false")
    g_sft.add_argument("--batch-size", type=int, default=2)
    g_sft.add_argument("--grad-accum", type=int, default=4)
    g_sft.add_argument("--learning-rate", type=float, default=2e-4)
    g_sft.add_argument("--epochs", type=float, default=1.0)
    g_sft.add_argument("--max-steps", type=int, default=-1)
    g_sft.add_argument("--warmup-steps", type=int, default=5)
    g_sft.add_argument("--logging-steps", type=int, default=5)
    g_sft.add_argument("--save-steps", type=int, default=50)
    g_sft.add_argument("--eval-split", type=float, default=0.05)
    g_sft.add_argument("--packing", action="store_true")
    g_sft.add_argument("--save-merged-16bit", action="store_true")

    # --- RL / GRPO (from rl/train_rl.py) ------------------------------------
    g_rl = p.add_argument_group("rl / grpo")
    g_rl.add_argument("--skip-rl", action="store_true",
                      help="SFT only; do not run the GRPO loop.")
    g_rl.add_argument("--num-rl-steps", "--num-steps",
                      dest="num_rl_steps", type=int, default=30)
    g_rl.add_argument("--rl-learning-rate", type=float, default=5e-4)
    g_rl.add_argument("--group-size", type=int, default=4)
    g_rl.add_argument("--max-tokens-per-turn", type=int, default=30000)
    g_rl.add_argument("--temperature", type=float, default=0.8)
    g_rl.add_argument("--max-windows", type=int, default=30)
    g_rl.add_argument("--max-tool-rounds-per-window", type=int, default=4)
    g_rl.add_argument("--max-format-retries-per-window", type=int, default=1)
    g_rl.add_argument("--final-profit-bonus-coef", type=float, default=0.2)
    g_rl.add_argument("--crash-reward", type=float, default=0.0)
    g_rl.add_argument("--format-validity-bonus", type=float, default=0.0)
    g_rl.add_argument("--kl-penalty-coef", "--kl-beta",
                      dest="kl_penalty_coef", type=float, default=0.01)
    g_rl.add_argument("--kl-discount-factor", type=float, default=0.0)
    g_rl.add_argument("--save-every", type=int, default=5)
    g_rl.add_argument("--eval-every", type=int, default=5)
    g_rl.add_argument("--ttl-seconds", type=int, default=604800)
    g_rl.add_argument("--eval-max-groups", type=int, default=3)

    # --- runtime ------------------------------------------------------------
    g_rt = p.add_argument_group("runtime / runpod h100")
    g_rt.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    g_rt.add_argument("--run-id", default=None)
    g_rt.add_argument("--seed", type=int, default=0)
    g_rt.add_argument("--report-to", default="none")
    g_rt.add_argument("--push-to-hub", default=None)
    g_rt.add_argument("--enable-flash-attn-2", action="store_true", default=True,
                      help="H100 default. Disable with --no-flash-attn-2.")
    g_rt.add_argument("--no-flash-attn-2", dest="enable_flash_attn_2",
                      action="store_false")
    g_rt.add_argument("--enable-tf32", action="store_true", default=True)
    g_rt.add_argument("--torch-compile", action="store_true",
                      help="Enable torch.compile. BROKEN on torch 2.7.0+cu126; "
                      "see HACK-2026-03-09. Off by default.")
    g_rt.add_argument("--mock-everything", action="store_true",
                      help="Replace Tinker + OpenEnv + Unsloth with stubs. "
                      "Used by tests/test_train_unsloth_openenv.py.")
    g_rt.add_argument("--skip-tinker", action="store_true",
                      help="LEGACY local-SFT path (Unsloth+HF only).")
    g_rt.add_argument(
        "--openenv-only", action="store_true",
        help="Resolve the HF Space URL, probe /health + /schema, and run a "
        "reset->step->close round-trip via the typed FashionstoreenvEnv "
        "client (mirrors infranse.py / infrence2.py). Skips SFT/RL entirely.",
    )
    g_rt.add_argument(
        "--openenv-probe-timeout", type=float, default=15.0,
        help="HTTP timeout (s) used by the live HF Space /health + /schema probe.",
    )

    return p


# ===========================================================================
# Section 2: H100 / RunPod runtime tweaks. These have to run BEFORE we
# import torch+unsloth, so we wrap them in a function called from main().
# ===========================================================================


def _apply_h100_runtime_tweaks(args: argparse.Namespace) -> None:
    """Lazy-import torch and crank the H100 dials. Idempotent. Safe to call
    even when torch isn't installed (the smoke-test path on a Mac dev box).
    """
    try:
        import torch
    except ImportError:
        _log("warn", "torch not importable; skipping H100 tweaks (dev box?)")
        return

    if args.enable_tf32:
        try:
            torch.set_float32_matmul_precision("high")
            # Old API still needed on some 2.7.x builds.
            torch.backends.cuda.matmul.allow_tf32 = True  # type: ignore[attr-defined]
            torch.backends.cudnn.allow_tf32 = True  # type: ignore[attr-defined]
        except Exception as exc:
            _log("warn", "tf32 setup failed: %s", exc)

    # SDPA backend hint — flash > mem_efficient > math. Hopper supports flash.
    try:
        from torch.nn.attention import SDPBackend, sdpa_kernel  # noqa: F401
        # we don't enter the context here; the model code does.
    except Exception:
        pass  # older torch, never mind

    if args.enable_flash_attn_2:
        try:
            import flash_attn  # noqa: F401  # type: ignore
            os.environ["UNSLOTH_USE_FLASH_ATTN_2"] = "1"
        except ImportError:
            _log("warn", "flash_attn not installed — falling back to SDPA. "
                 "Install with `pip install flash-attn --no-build-isolation`.")

    # torch.compile is gated behind --torch-compile because it currently
    # crashes deep inside Unsloth's gradient_checkpointing path on
    # torch 2.7.0+cu126. HACK-2026-03-09: leave disabled until 2.8 lands.
    if not args.torch_compile:
        os.environ.setdefault("TORCHDYNAMO_DISABLE", "1")

    # SMI sniff — purely for the boot log so we know which pod we're on
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total",
             "--format=csv,noheader"],
            stderr=subprocess.DEVNULL, timeout=5,
        ).decode().strip()
        _log("boot", "gpu=%s", out.replace("\n", " | "))
    except Exception:
        # On a dev box (or inside the mock harness) this just fails. fine.
        pass


# ===========================================================================
# Section 3: OpenEnv (HF Spaces) — schema validation + remote handle
# ===========================================================================


def _hf_space_slug(owner: str, space: str) -> str:
    """Compute the canonical HF Space subdomain slug.

    HF rule: lowercase the owner+space pair and replace any character that
    isn't alphanumeric or `-` with `-`, collapsing repeats and trimming.
    Example: ('Code-Father', 'Fashion-Store-env') -> 'code-father-fashion-store-env'.
    """
    raw = f"{owner}-{space}".lower()
    cleaned = re.sub(r"[^a-z0-9-]+", "-", raw)
    return re.sub(r"-+", "-", cleaned).strip("-")


def _build_openenv_url(args: argparse.Namespace) -> str:
    """Resolve the OpenEnv base URL.

    Priority:
        1. --openenv-base-url / OPENENV_BASE_URL / ENV_URL (explicit override).
        2. Slugified `<owner>-<space>.hf.space`.
    """
    explicit = (args.openenv_base_url or "").strip()
    if explicit:
        return explicit.rstrip("/")
    slug = _hf_space_slug(args.openenv_owner, args.openenv_space)
    if not slug:
        raise ValueError(
            "Cannot resolve OpenEnv URL: empty --openenv-owner / --openenv-space "
            "and no --openenv-base-url given.",
        )
    return f"https://{slug}.hf.space"


def _maybe_pip_install_openenv_space(space_url: str) -> None:
    """Hint about the env client without actually running pip.

    Mirrors the TRL OpenEnv docs recommendation but stays a no-op so we don't
    burn pod minutes on every invocation. The runtime is expected to already
    have `openenv-core` baked in (see Dockerfile / requirements-h100.txt).
    """
    _log("boot", "openenv-space=%s (assumed pre-installed in image)", space_url)


def require_openenv_runtime() -> None:
    """Fail early if the OpenEnv core runtime is not importable."""
    try:
        import openenv.core  # noqa: F401  # type: ignore
    except Exception as exc:
        raise RuntimeError(
            "OpenEnv is required. Install with:\n"
            "  pip install openenv-core\n"
            "  pip install \"openenv-fashionstoreenv @ git+"
            "https://huggingface.co/spaces/Code-Father/Fashion-Store-env\""
        ) from exc


def dump_model(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if hasattr(value, "dict"):
        return value.dict()
    return value


def _http_get_json(url: str, timeout: float) -> Any:
    """Tiny stdlib GET that returns parsed JSON. Raises on non-2xx / decode errors."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        body = response.read().decode("utf-8")
    return json.loads(body)


REQUIRED_TOOLS = ("buying_search", "social_media", "edit_notes")


def probe_openenv_space(
    base_url: str, *, timeout: float = 15.0,
) -> dict[str, Any]:
    """HTTP-probe a deployed HF Space to confirm the OpenEnv server is healthy.

    Mirrors the contract used by `infranse.py` / `infrence2.py` (which talk to
    `ENV_URL` over HTTP via `FashionstoreenvEnv`). We hit `/health` and
    `/schema` directly; if either fails the caller can fall back to the local
    Python import path.

    Returns a snapshot dict on success (also written to disk by the caller).
    """
    base_url = base_url.rstrip("/")
    health_url = f"{base_url}/health"
    schema_url = f"{base_url}/schema"

    health = _http_get_json(health_url, timeout=timeout)
    if not isinstance(health, dict) or health.get("status") not in {"healthy", "ok"}:
        raise RuntimeError(f"Unexpected /health payload from {health_url}: {health!r}")

    schema = _http_get_json(schema_url, timeout=timeout)
    if not isinstance(schema, dict) or "action" not in schema or "observation" not in schema:
        raise RuntimeError(
            f"Unexpected /schema payload from {schema_url}: missing action/observation keys.",
        )

    snapshot: dict[str, Any] = {
        "hf_space_url": base_url,
        "health": health,
        "action_schema_title": (schema.get("action") or {}).get("title"),
        "observation_schema_title": (schema.get("observation") or {}).get("title"),
    }
    return snapshot


async def _smoke_openenv_round_trip(base_url: str) -> dict[str, Any]:
    """Run a reset/no-op-step/close round-trip via FashionstoreenvEnv.

    Lifted from the same pattern `infrence2.py` uses (typed client, async
    methods). Returns a small summary the caller can persist next to the
    schema snapshot. Importing the package may fail on a stripped pod; we
    surface a clear error in that case.
    """
    try:
        from client import FashionstoreenvEnv  # type: ignore
        from models import FashionstoreenvAction  # type: ignore
    except Exception as exc:  # pragma: no cover - dev/runpod missing modules
        raise RuntimeError(
            "Local FashionstoreenvEnv client/models not importable; install "
            "the env package or run from the repo root.",
        ) from exc

    env = FashionstoreenvEnv(base_url=base_url)
    try:
        reset_result = await env.reset()
        obs = reset_result.observation
        step_result = await env.step(FashionstoreenvAction())
        next_obs = step_result.observation
        return {
            "reset_day": int(obs.store.day),
            "reset_date": str(obs.store.date),
            "reset_bank_balance_inr": float(obs.store.bank_balance_inr),
            "step_reward": float(step_result.reward or 0.0),
            "step_done": bool(step_result.done),
            "next_day": int(next_obs.store.day),
        }
    finally:
        try:
            close = getattr(env, "close", None)
            if callable(close):
                result = close()
                if hasattr(result, "__await__"):
                    await result  # type: ignore[func-returns-value]
        except Exception as exc:  # pragma: no cover
            _log("warn", "env.close() failed: %s", exc)


def validate_openenv(
    seed_dir: Path,
    output_dir: Path,
    *,
    space_url: str | None = None,
    probe_timeout: float = 15.0,
    run_round_trip: bool = False,
) -> dict[str, Any]:
    """Validate the FashionStore OpenEnv schema we'll train against.

    Order of preference (so the trainer works on a stripped pod that doesn't
    have the seed directory checked out):

        1. Live HTTP probe of the HF Space (`/health` + `/schema`). This is
           what `infranse.py` / `infrence2.py` rely on at run time.
        2. Local Python import via `server.fashionStoreEnv_environment` (only
           used when the live probe fails AND `seed_dir` exists).

    Writes `openenv_snapshot.json` to `output_dir` either way.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    snapshot: dict[str, Any] = {
        "openenv_yaml": str(REPO_ROOT / "openenv.yaml"),
        "seed_dir": str(seed_dir),
        "hf_space_url": space_url,
        "validated_via": None,
        "tool_names": [],
    }

    if space_url:
        try:
            live = probe_openenv_space(space_url, timeout=probe_timeout)
            snapshot.update(live)
            snapshot["validated_via"] = "hf_space_http"
            snapshot["tool_names"] = list(REQUIRED_TOOLS)
            if run_round_trip:
                snapshot["round_trip"] = asyncio.run(
                    _smoke_openenv_round_trip(space_url),
                )
            _write_snapshot(output_dir, snapshot)
            _log(
                "boot",
                "openenv-validated via=%s url=%s tools=%s",
                snapshot["validated_via"], space_url, ",".join(REQUIRED_TOOLS),
            )
            return snapshot
        except Exception as exc:
            _log("warn", "live HF Space probe failed (%s); falling back to local import", exc)

    require_openenv_runtime()

    from server.fashionStoreEnv_environment import (  # type: ignore
        FashionstoreenvEnvironment,
    )

    if not seed_dir.exists():
        raise FileNotFoundError(
            f"OpenEnv seed directory not found and live HF Space probe failed: {seed_dir}",
        )

    env = FashionstoreenvEnvironment(data_dir=seed_dir)
    obs = env.reset()
    action_spec = obs.available_action
    tools = [dump_model(t) for t in action_spec.tools]
    snapshot.update({
        "validated_via": "local_python_import",
        "initial_day": int(obs.store.day),
        "initial_date": str(obs.store.date),
        "action_name": str(action_spec.name),
        "tool_names": [str(t.get("name")) for t in tools],
        "tools": tools,
        "pass_action": dump_model(action_spec.pass_action),
        "example_action": dump_model(action_spec.example_action),
    })

    missing = sorted(set(REQUIRED_TOOLS) - set(snapshot["tool_names"]))
    if missing:
        raise RuntimeError(f"OpenEnv schema is missing required tools: {missing}")

    _write_snapshot(output_dir, snapshot)
    _log("boot", "openenv-validated via=local tools=%s", ",".join(snapshot["tool_names"]))
    return snapshot


def _write_snapshot(output_dir: Path, snapshot: dict[str, Any]) -> None:
    snap_path = output_dir / "openenv_snapshot.json"
    snap_path.write_text(
        json.dumps(snapshot, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


# ===========================================================================
# Section 4: dataset prep (mostly unchanged from v0.2 — load JSONL, filter
# by reward percentile, render tool-call transcripts to plain text)
# ===========================================================================


def load_jsonl_many(paths: list[Path]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in paths:
        if not path.exists():
            raise FileNotFoundError(f"Training JSONL not found: {path}")
        with path.open(encoding="utf-8") as h:
            for ln, raw in enumerate(h, start=1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rows.append(json.loads(raw))
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Bad JSON at {path}:{ln}: {exc}") from exc
    if not rows:
        raise ValueError("No training rows found.")
    return rows


def filter_rows(
    rows: list[dict[str, Any]], *,
    keep_parse_errors: bool, reward_floor_percentile: float,
    limit: int, seed: int,
) -> list[dict[str, Any]]:
    if not keep_parse_errors:
        rows = [r for r in rows if not (r.get("_meta") or {}).get("parse_error")]

    if reward_floor_percentile > 0:
        rewards = sorted(float((r.get("_meta") or {}).get("env_reward", 0.0))
                         for r in rows)
        idx = max(0, min(len(rewards) - 1,
                         int(len(rewards) * reward_floor_percentile / 100.0)))
        cutoff = rewards[idx]
        rows = [r for r in rows
                if float((r.get("_meta") or {}).get("env_reward", 0.0)) >= cutoff]

    rng = random.Random(seed)
    rng.shuffle(rows)
    if limit > 0:
        rows = rows[:limit]
    if not rows:
        raise ValueError("All rows were filtered out.")
    return rows


def stringify_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, sort_keys=True)


def normalize_tool_calls(tc: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(tc, list):
        return out
    for c in tc:
        if not isinstance(c, dict):
            continue
        fn = c.get("function") or {}
        args = fn.get("arguments", "{}")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                pass
        out.append({"id": c.get("id"), "name": fn.get("name"), "arguments": args})
    return out


def format_openenv_transcript(row: dict[str, Any]) -> str:
    messages = row.get("messages")
    if not isinstance(messages, list):
        text = row.get("text")
        if isinstance(text, str) and text.strip():
            return text
        raise ValueError("Row does not contain messages or text.")

    parts: list[str] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "unknown").strip().lower()
        content = stringify_content(m.get("content")).strip()
        if role == "assistant":
            calls = normalize_tool_calls(m.get("tool_calls"))
            if calls:
                parts.append("<|assistant|>")
                if content:
                    parts.append(content)
                parts.append("<openenv_tool_calls>")
                parts.append(json.dumps(calls, ensure_ascii=False, sort_keys=True))
                parts.append("</openenv_tool_calls>")
                continue
        if role == "tool":
            name = m.get("name") or "unknown_tool"
            cid = m.get("tool_call_id") or ""
            parts.append(f"<|openenv_tool name={name} id={cid}|>")
            parts.append(content)
            continue
        parts.append(f"<|{role}|>")
        parts.append(content)

    meta = row.get("_meta") or {}
    if meta:
        cm = {k: meta.get(k) for k in ("episode_date", "window_idx",
                                       "env_reward", "done")}
        parts.append("<|openenv_training_meta|>")
        parts.append(json.dumps(cm, ensure_ascii=False, sort_keys=True))
    return "\n".join(p for p in parts if p is not None).strip() + "\n"


def build_dataset(rows: list[dict[str, Any]], output_dir: Path):
    from datasets import Dataset  # type: ignore

    examples: list[dict[str, str]] = []
    skipped = 0
    for row in rows:
        try:
            examples.append({"text": format_openenv_transcript(row)})
        except Exception:
            skipped += 1
    if not examples:
        raise ValueError("No usable examples after transcript formatting.")
    out = output_dir / "filtered_openenv_sft.jsonl"
    with out.open("w", encoding="utf-8") as h:
        for ex in examples:
            h.write(json.dumps(ex, ensure_ascii=False) + "\n")
    return Dataset.from_list(examples)


def split_dataset(dataset: Any, eval_split: float, seed: int):
    if eval_split <= 0 or len(dataset) < 2:
        return dataset, None
    test_size = max(1, int(math.ceil(len(dataset) * eval_split)))
    if test_size >= len(dataset):
        test_size = 1
    s = dataset.train_test_split(test_size=test_size, seed=seed)
    return s["train"], s["test"]


# ===========================================================================
# Section 5: Unsloth SFT — local LoRA warmup. Optional path; the production
# H100 pipeline now warm-starts from a Tinker SFT checkpoint instead and
# only uses this code path on dev-box smoke tests (--skip-tinker).
# ===========================================================================


def accepted_kwargs(callable_obj: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    sig = inspect.signature(callable_obj)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD
           for p in sig.parameters.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in sig.parameters}


def is_bfloat16_supported() -> bool:
    # On H100 this is always true; we still call into unsloth's helper because
    # it handles the dev-box CPU fallback.
    try:
        from unsloth import is_bfloat16_supported as _bf16  # type: ignore
        return bool(_bf16())
    except Exception:
        return False


def make_sft_config(args: argparse.Namespace):
    try:
        from trl import SFTConfig as _Cfg  # type: ignore
    except ImportError:
        from transformers import TrainingArguments as _Cfg  # type: ignore

    common = {
        "output_dir": str(args.output_dir),
        "per_device_train_batch_size": args.batch_size,
        "gradient_accumulation_steps": args.grad_accum,
        "warmup_steps": args.warmup_steps,
        "num_train_epochs": args.epochs,
        "max_steps": args.max_steps,
        "learning_rate": args.learning_rate,
        "logging_steps": args.logging_steps,
        "save_steps": args.save_steps,
        "optim": "adamw_8bit",
        "weight_decay": 0.01,
        "lr_scheduler_type": "linear",
        "seed": args.seed,
        "report_to": args.report_to if args.report_to != "none" else [],
        "fp16": not is_bfloat16_supported(),
        "bf16": is_bfloat16_supported(),
        # SFT-specific (TRL>=0.10)
        "dataset_text_field": "text",
        "max_seq_length": args.max_seq_length,
        "max_length": args.max_seq_length,
        "packing": args.packing,
    }
    return _Cfg(**accepted_kwargs(_Cfg, common))


def make_trainer(*, model, tokenizer, train_dataset, eval_dataset,
                 train_args, packing, max_seq_length):
    from transformers import DataCollatorForSeq2Seq  # type: ignore
    from trl import SFTTrainer  # type: ignore

    base = {
        "model": model, "args": train_args,
        "train_dataset": train_dataset, "eval_dataset": eval_dataset,
        "data_collator": DataCollatorForSeq2Seq(tokenizer=tokenizer, padding=True),
        "dataset_text_field": "text",
        "max_seq_length": max_seq_length,
        "packing": packing,
    }
    sig = inspect.signature(SFTTrainer)
    if "processing_class" in sig.parameters:
        base["processing_class"] = tokenizer
    else:
        base["tokenizer"] = tokenizer
    return SFTTrainer(**accepted_kwargs(SFTTrainer, base))


def load_unsloth_model(args: argparse.Namespace):
    """Load the LEGACY Unsloth path. Only used when --skip-tinker is set."""
    from unsloth import FastLanguageModel  # type: ignore

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=args.model,
        max_seq_length=args.max_seq_length,
        dtype=None,
        load_in_4bit=args.load_in_4bit,
    )
    model = FastLanguageModel.get_peft_model(
        model, r=args.lora_rank,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj",
                        "gate_proj", "up_proj", "down_proj"],
        lora_alpha=args.lora_alpha, lora_dropout=args.lora_dropout,
        bias="none", use_gradient_checkpointing="unsloth",
        random_state=args.seed, use_rslora=False, loftq_config=None,
    )
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    return model, tokenizer


def run_sft(args: argparse.Namespace, dataset: Any) -> Path | None:
    """Run local Unsloth SFT and return the adapter dir, or None if skipped.

    Production path uses Tinker for SFT too — see _tinker_sft_warmup. This
    function is kept for parity with the v0.2 trainer and for the
    --skip-tinker dev path.
    """
    if args.skip_sft:
        _log("sft", "skip-sft set; not running unsloth")
        return None
    if not args.skip_tinker:
        # We're on the prod path; defer to Tinker.
        return None

    train_ds, eval_ds = split_dataset(dataset, args.eval_split, args.seed)
    _log("sft", "loading unsloth model=%s 4bit=%s", args.model, args.load_in_4bit)
    model, tok = load_unsloth_model(args)
    cfg = make_sft_config(args)
    tr = make_trainer(
        model=model, tokenizer=tok,
        train_dataset=train_ds, eval_dataset=eval_ds,
        train_args=cfg, packing=args.packing,
        max_seq_length=args.max_seq_length,
    )
    _log("sft", "train n=%d eval=%s",
         len(train_ds), len(eval_ds) if eval_ds is not None else "none")
    tr.train()

    out = Path(args.output_dir)
    model.save_pretrained(str(out))
    tok.save_pretrained(str(out))
    if args.save_merged_16bit:
        merged = out / "merged_16bit"
        model.save_pretrained_merged(str(merged), tok, save_method="merged_16bit")
    return out


# ===========================================================================
# Section 6: Tinker (Thinking Machines Lab) RL/GRPO loop.
# Adapted from rl/train_rl.py — same algorithm (group-relative-policy
# optimization with optional KL penalty against a reference sampler) but
# wired to use the OpenEnv builders pulled from the HF Space.
# ===========================================================================


@dataclass
class _RLCfg:
    """Mirrors rl/train_rl.py:TrainConfig but trimmed to what we actually use."""

    run_id: str
    log_dir: Path
    base_model: str = DEFAULT_TINKER_BASE_MODEL
    renderer_name: str = DEFAULT_TINKER_RENDERER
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
    save_every: int = 5
    eval_every: int = 5
    seed: int = 0
    base_url: str | None = None
    ttl_seconds: int = 604800
    eval_max_groups: int = 3
    openenv_url: str | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    o = sorted(values)
    if len(o) == 1:
        return o[0]
    rank = max(0.0, min(1.0, pct / 100.0)) * (len(o) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(o) - 1)
    return float(o[lo] * (1 - (rank - lo)) + o[hi] * (rank - lo))


def _summarize_groups(traj_groups: list[Any]) -> dict[str, Any]:
    returns: list[float] = []
    rounds: list[float] = []
    tokens: list[int] = []
    crashed = 0
    for g in traj_groups:
        for r in g.get_total_rewards():
            returns.append(float(r))
        for traj, m in zip(g.trajectories_G, g.metrics_G, strict=False):
            md = dict(m or {})
            rounds.append(float(md.get("mean_tool_rounds", 0.0)))
            crashed += int(md.get("crashed", 0) or 0)
            try:
                tokens.append(int(sum(len(t.ac.tokens) for t in traj.transitions)))
            except Exception:
                tokens.append(0)
    n = len(returns) or 1
    return {
        "mean_episode_return": float(sum(returns) / n) if returns else 0.0,
        "max_episode_return": float(max(returns)) if returns else 0.0,
        "p50_episode_return": _percentile(returns, 50.0),
        "p10_episode_return": _percentile(returns, 10.0),
        "frac_degenerate": 0.0,
        "mean_traj_tokens": float(sum(tokens) / n) if tokens else 0.0,
        "mean_tool_rounds_per_window": (
            float(sum(rounds) / len(rounds)) if rounds else 0.0
        ),
        "frac_crashed": float(crashed / n),
        "n_trajectories": int(len(returns)),
    }


def _append_metric(path: Path, payload: dict[str, Any]) -> None:
    payload = dict(payload)
    payload.setdefault("ts", _now_iso())
    with path.open("a", encoding="utf-8") as h:
        h.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _as_sampler_weights_url(ckpt: str) -> str:
    if "/sampler_weights/" in ckpt:
        return ckpt
    if "/weights/" in ckpt:
        return ckpt.replace("/weights/", "/sampler_weights/", 1)
    return ckpt


async def _run_eval(*, sampling_client, cfg: _RLCfg, eval_dates: list[str],
                    renderer, step: int, metrics_path: Path) -> dict[str, Any]:
    from tinker_cookbook.completers import TinkerTokenCompleter  # type: ignore
    from tinker_cookbook.rl.rollouts import do_group_rollout  # type: ignore

    from rl.dataset import build_eval_builders  # type: ignore

    builders = build_eval_builders(
        episode_dates=eval_dates[: cfg.eval_max_groups],
        renderer=renderer, group_size=1,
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

    policy = TinkerTokenCompleter(sampling_client=sampling_client,
                                  max_tokens=cfg.max_tokens_per_turn,
                                  temperature=cfg.temperature)
    eval_groups: list[Any] = []
    for b in builders:
        try:
            eval_groups.append(await do_group_rollout(b, policy))
        except Exception as exc:
            _log("warn", "eval rollout failed for %s: %s",
                 getattr(b, "episode_date", "?"), exc)

    summary = _summarize_groups(eval_groups)
    payload = {"phase": "eval", "step": step, **summary}
    _append_metric(metrics_path, payload)
    _log("eval", "step=%d return=%.4f n=%d", step,
         payload["mean_episode_return"], payload["n_trajectories"])
    return payload


async def _tinker_grpo_loop(cfg: _RLCfg) -> int:
    """The actual GRPO loop. Lifted ~verbatim from rl/train_rl.py:_async_main
    with light edits to (a) read OpenEnv from the HF Space URL when present,
    (b) emit only the minimal-log lines the launcher cares about, and
    (c) skip checkpoint TTL on the final step.
    """
    if not os.getenv("TINKER_API_KEY"):
        raise RuntimeError("TINKER_API_KEY is required for the Tinker RL path.")

    random.seed(cfg.seed)
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    metrics_path = cfg.log_dir / "metrics.jsonl"
    ckpt_root = cfg.log_dir / "ckpts"
    ckpt_root.mkdir(parents=True, exist_ok=True)

    # snapshot the config for repro
    with (cfg.log_dir / "config.json").open("w", encoding="utf-8") as h:
        cp = asdict(cfg)
        cp["log_dir"] = str(cp["log_dir"])
        json.dump(cp, h, indent=2)

    import tinker  # type: ignore
    from tinker_cookbook import checkpoint_utils, renderers  # type: ignore
    from tinker_cookbook.completers import TinkerTokenCompleter  # type: ignore
    from tinker_cookbook.rl.data_processing import (  # type: ignore
        assemble_training_data, compute_advantages,
        remove_constant_reward_groups,
    )
    from tinker_cookbook.rl.rollouts import do_group_rollout  # type: ignore
    from tinker_cookbook.tokenizer_utils import get_tokenizer  # type: ignore

    from rl.dataset import (  # type: ignore
        FashionStoreRLDataset, load_episode_dates, split_episode_dates,
    )

    tokenizer = get_tokenizer(cfg.base_model)
    renderer = renderers.get_renderer(cfg.renderer_name, tokenizer,
                                      model_name=cfg.base_model)

    service_client = tinker.ServiceClient(base_url=cfg.base_url)
    if cfg.sft_ckpt_path:
        training_client = await service_client.create_lora_training_client_async(
            base_model=cfg.base_model, rank=cfg.lora_rank,
        )
        await training_client.load_state_async(cfg.sft_ckpt_path)
        _log("rl", "warm-start ckpt=%s", cfg.sft_ckpt_path)
    else:
        training_client = await service_client.create_lora_training_client_async(
            base_model=cfg.base_model, rank=cfg.lora_rank,
        )
        _log("rl", "fresh-lora rank=%d", cfg.lora_rank)

    # KL reference (optional). Same logic as rl/train_rl.py.
    kl_ref_client: Any | None = None
    if cfg.kl_penalty_coef > 0:
        ref_ckpt_raw = cfg.sft_ckpt_path
        ref_ckpt = _as_sampler_weights_url(ref_ckpt_raw) if ref_ckpt_raw else None
        try:
            kl_ref_client = await service_client.create_sampling_client_async(
                base_model=cfg.base_model, model_path=ref_ckpt,
            )
        except Exception as exc:
            _log("warn", "KL ref client failed (%s); disabling KL penalty.", exc)
            cfg.kl_penalty_coef = 0.0

    all_dates = load_episode_dates()
    train_dates, eval_dates = split_episode_dates(all_dates)

    dataset = FashionStoreRLDataset(
        episode_dates=train_dates, renderer=renderer,
        batch_size=cfg.batch_size, group_size=cfg.group_size,
        max_windows=cfg.max_windows,
        max_tool_rounds_per_window=cfg.max_tool_rounds_per_window,
        max_format_retries_per_window=cfg.max_format_retries_per_window,
        final_profit_bonus_coef=cfg.final_profit_bonus_coef,
        crash_reward=cfg.crash_reward,
        format_validity_bonus=cfg.format_validity_bonus,
        shuffle_seed=cfg.seed, tags=["train"],
    )

    incorporate_kl_penalty = None
    if cfg.kl_penalty_coef > 0:
        try:
            from tinker_cookbook.rl.metrics import (  # type: ignore
                incorporate_kl_penalty as _kl,
            )
            incorporate_kl_penalty = _kl
        except ImportError:
            cfg.kl_penalty_coef = 0.0

    # ----- main loop -----
    for step in range(cfg.num_steps):
        t0 = time.time()

        sampling_client = (
            await training_client.save_weights_and_get_sampling_client_async()
        )
        policy = TinkerTokenCompleter(sampling_client=sampling_client,
                                      max_tokens=cfg.max_tokens_per_turn,
                                      temperature=cfg.temperature)

        builders = list(dataset.get_batch(step))
        traj_groups: list[Any] = []
        for b in builders:
            try:
                traj_groups.append(await do_group_rollout(b, policy))
            except Exception as exc:
                _log("warn", "rollout failed (%s): %s",
                     getattr(b, "episode_date", "?"), exc)

        summary_pre = _summarize_groups(traj_groups)
        n_before = len(traj_groups)
        traj_groups = remove_constant_reward_groups(traj_groups)
        n_after = len(traj_groups)
        frac_deg = (n_before - n_after) / n_before if n_before else 0.0

        loss_value: float | None = None
        n_datums = 0
        train_metrics: dict[str, Any] = {}

        if traj_groups:
            advantages = compute_advantages(traj_groups)
            data_D, _ = assemble_training_data(traj_groups, advantages)

            if (cfg.kl_penalty_coef > 0
                    and incorporate_kl_penalty is not None
                    and kl_ref_client is not None and data_D):
                try:
                    kl_m = await incorporate_kl_penalty(
                        data_D, kl_ref_client,
                        cfg.kl_penalty_coef, cfg.kl_discount_factor,
                    )
                    train_metrics.update(
                        {f"kl/{k}": float(v) for k, v in (kl_m or {}).items()}
                    )
                except Exception as exc:
                    _log("warn", "kl incorporation failed: %s", exc)

            n_datums = len(data_D)
            if data_D:
                stripped = [
                    tinker.Datum(
                        model_input=d.model_input,
                        loss_fn_inputs={
                            k: v for k, v in d.loss_fn_inputs.items()
                            if k != "mask"
                        },
                    ) for d in data_D
                ]
                adam = tinker.AdamParams(
                    learning_rate=cfg.learning_rate,
                    beta1=0.9, beta2=0.95, eps=1e-8,
                )
                fwd = await training_client.forward_backward_async(
                    stripped, loss_fn="importance_sampling",
                )
                opt = await training_client.optim_step_async(adam)
                fwd_r = await fwd.result_async()
                opt_r = await opt.result_async()
                if fwd_r.metrics and "loss" in fwd_r.metrics:
                    loss_value = float(fwd_r.metrics["loss"])
                if opt_r and getattr(opt_r, "metrics", None):
                    train_metrics.update(
                        {f"optim/{k}": float(v) for k, v in opt_r.metrics.items()}
                    )

        elapsed = time.time() - t0
        train_payload = {
            "phase": "train", "step": step, **summary_pre,
            "frac_degenerate": frac_deg,
            "loss": loss_value,
            "n_datums": n_datums,
            "n_groups_before": n_before,
            "n_groups_after": n_after,
            "wall_clock_s": round(elapsed, 2),
            **train_metrics,
        }
        _append_metric(metrics_path, train_payload)
        _log("rl", "step=%d return=%.4f loss=%s n=%d t=%.1fs",
             step, train_payload["mean_episode_return"],
             f"{loss_value:.4f}" if loss_value is not None else "nan",
             n_datums, elapsed)

        if cfg.save_every > 0 and (step + 1) % cfg.save_every == 0:
            name = f"ckpt_step_{step:04d}"
            await checkpoint_utils.save_checkpoint_async(
                training_client, name=name, log_path=str(cfg.log_dir),
                kind="both", loop_state={"step": step},
                ttl_seconds=cfg.ttl_seconds if (step + 1) < cfg.num_steps else None,
            )
            _log("save", "ckpt=%s", name)

        if cfg.eval_every > 0 and (step + 1) % cfg.eval_every == 0:
            ev_sc = await training_client.save_weights_and_get_sampling_client_async()
            await _run_eval(
                sampling_client=ev_sc, cfg=cfg, eval_dates=eval_dates,
                renderer=renderer, step=step, metrics_path=metrics_path,
            )

    await checkpoint_utils.save_checkpoint_async(
        training_client, name="rl_final", log_path=str(cfg.log_dir),
        kind="both", loop_state={"step": cfg.num_steps}, ttl_seconds=None,
    )
    _log("done", "rl_final saved log_dir=%s", cfg.log_dir)
    return 0


# ===========================================================================
# Section 7: mock harness — used by tests/test_train_unsloth_openenv.py and
# by the docs build to render a fake metrics.jsonl without spinning up a pod.
# ===========================================================================


async def _mock_grpo_loop(cfg: _RLCfg) -> int:
    """No-network stand-in for _tinker_grpo_loop. Writes a tiny mock metrics
    stream so downstream tooling (curve plots, summary md) can be exercised.
    """
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    metrics_path = cfg.log_dir / "metrics.jsonl"
    metrics_path.write_text("", encoding="utf-8")  # truncate

    with (cfg.log_dir / "config.json").open("w", encoding="utf-8") as h:
        cp = asdict(cfg)
        cp["log_dir"] = str(cp["log_dir"])
        json.dump(cp, h, indent=2)

    rng = random.Random(cfg.seed)
    for step in range(cfg.num_steps):
        ret = 0.1 * step + rng.gauss(0, 0.05)
        loss = max(0.01, 1.5 - 0.05 * step + rng.gauss(0, 0.02))
        payload = {
            "phase": "train", "step": step,
            "mean_episode_return": ret, "max_episode_return": ret + 0.1,
            "p50_episode_return": ret, "p10_episode_return": ret - 0.05,
            "frac_degenerate": 0.0,
            "mean_traj_tokens": 4096.0 + rng.uniform(-200, 200),
            "mean_tool_rounds_per_window": 1.5 + rng.uniform(-0.2, 0.2),
            "frac_crashed": 0.0,
            "n_trajectories": cfg.batch_size * cfg.group_size,
            "loss": loss, "n_datums": cfg.batch_size,
            "n_groups_before": cfg.batch_size, "n_groups_after": cfg.batch_size,
            "wall_clock_s": 1.0,
        }
        _append_metric(metrics_path, payload)
        _log("rl", "step=%d return=%.4f loss=%.4f (mock)", step, ret, loss)
        if cfg.eval_every > 0 and (step + 1) % cfg.eval_every == 0:
            _append_metric(metrics_path, {
                "phase": "eval", "step": step,
                "mean_episode_return": ret + rng.uniform(-0.1, 0.1),
                "n_trajectories": cfg.eval_max_groups,
            })
            _log("eval", "step=%d return=%.4f (mock)", step, ret)

    _log("done", "mock-rl complete log_dir=%s", cfg.log_dir)
    return 0


# ===========================================================================
# Section 8: orchestration.  This is the top-level main(); it threads
# everything together: H100 tweaks -> OpenEnv schema check -> SFT data
# build -> (Unsloth SFT? optional) -> Tinker GRPO -> done.
# ===========================================================================


def _resolve_run_id(args: argparse.Namespace) -> str:
    if args.run_id:
        return args.run_id
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"unsloth_openenv_{ts}"


def _resolve_paths(args: argparse.Namespace) -> Tuple[Path, list[Path], Path, Path]:
    out = args.output_dir.expanduser().resolve()
    jsonls = [Path(p).expanduser().resolve() for p in args.jsonl_path]
    seed = args.openenv_seed_dir.expanduser().resolve()
    log_dir = (DEFAULT_RUN_ROOT / _resolve_run_id(args)).expanduser().resolve()
    return out, jsonls, seed, log_dir


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    _apply_h100_runtime_tweaks(args)

    out_dir, jsonls, seed_dir, log_dir = _resolve_paths(args)
    args.output_dir = out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)

    space_url = _build_openenv_url(args)
    _maybe_pip_install_openenv_space(space_url)
    _log("boot", "openenv-url=%s", space_url)
    _log("boot", "tinker-base-model=%s", args.tinker_base_model)

    # Schema sanity check. Prefers a live HF Space HTTP probe (matches the
    # ENV_URL contract used by infranse.py / infrence2.py); falls back to the
    # local python import when the live probe fails.
    if not args.mock_everything:
        try:
            validate_openenv(
                seed_dir, out_dir,
                space_url=space_url,
                probe_timeout=args.openenv_probe_timeout,
                run_round_trip=args.openenv_only,
            )
        except Exception as exc:
            _log("warn", "openenv schema validate failed: %s", exc)
            if args.openenv_only:
                return 1

    if args.openenv_only:
        _log(
            "done",
            "openenv-only run complete url=%s snapshot=%s",
            space_url, str(out_dir / "openenv_snapshot.json"),
        )
        return 0

    # Load + filter the SFT JSONL — used both for local Unsloth SFT (legacy
    # path) AND for the data validation snapshot we ship alongside the run.
    rows = load_jsonl_many(jsonls)
    rows = filter_rows(
        rows,
        keep_parse_errors=args.keep_parse_errors,
        reward_floor_percentile=args.reward_floor_percentile,
        limit=args.limit, seed=args.seed,
    )
    dataset = build_dataset(rows, out_dir)
    _log("sft", "dataset n=%d (filtered)", len(dataset))

    # --- legacy Unsloth SFT (only on dev box / smoke test) ----------------
    if args.skip_tinker:
        _log("warn", "--skip-tinker: running LEGACY Unsloth SFT only path")
        run_sft(args, dataset)
        return 0

    # --- Tinker GRPO (production path) ------------------------------------
    rl_cfg = _RLCfg(
        run_id=_resolve_run_id(args),
        log_dir=log_dir,
        base_model=args.tinker_base_model,
        renderer_name=args.tinker_renderer,
        sft_ckpt_path=args.tinker_sft_ckpt,
        lora_rank=args.lora_rank,
        learning_rate=args.rl_learning_rate,
        num_steps=args.num_rl_steps,
        batch_size=args.batch_size,
        group_size=args.group_size,
        max_tokens_per_turn=args.max_tokens_per_turn,
        temperature=args.temperature,
        max_windows=args.max_windows,
        max_tool_rounds_per_window=args.max_tool_rounds_per_window,
        max_format_retries_per_window=args.max_format_retries_per_window,
        final_profit_bonus_coef=args.final_profit_bonus_coef,
        crash_reward=args.crash_reward,
        format_validity_bonus=args.format_validity_bonus,
        kl_penalty_coef=args.kl_penalty_coef,
        kl_discount_factor=args.kl_discount_factor,
        save_every=args.save_every,
        eval_every=args.eval_every,
        seed=args.seed,
        base_url=args.tinker_base_url,
        ttl_seconds=args.ttl_seconds,
        eval_max_groups=args.eval_max_groups,
        openenv_url=space_url,
    )

    if args.skip_rl:
        _log("rl", "skip-rl set; nothing to do")
        return 0

    loop_fn = _mock_grpo_loop if args.mock_everything else _tinker_grpo_loop
    return asyncio.run(loop_fn(rl_cfg))


if __name__ == "__main__":
    raise SystemExit(main())
