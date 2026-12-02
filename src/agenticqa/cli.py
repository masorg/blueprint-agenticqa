"""Command-line entry points.

Phase 1: `agenticqa run-local --path <repo>` exercises the full execution core
(checkout -> venv -> discover -> classify -> run each layer) with no web server,
no LLM, and no GitHub. This is the harness that proves the engine end-to-end.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import defaultdict

from .classify import heuristic_layer
from .execution.base import WorkspaceSpec
from .execution.subprocess_venv import SubprocessVenvExecutor
from .models.enums import LayerId, TestOutcome
from .models.pyramid import TestClassification
from .models.run import TestResult
from .runners.registry import select_runner

_SYMBOL = {TestOutcome.PASSED: "✓", TestOutcome.FAILED: "✗", TestOutcome.SKIPPED: "‑", TestOutcome.ERROR: "✗"}


async def _run_local(path: str, bug: bool) -> int:
    executor = SubprocessVenvExecutor()
    spec = WorkspaceSpec(
        source="local",
        local_path=path,
        extra_env={"INVENTORY_ORDERS_BUG": "1"} if bug else {},
    )
    print(f"→ Preparing workspace from {path} (checkout + venv + install)…")
    workspace = await executor.prepare(spec)
    async with workspace:
        runner = await select_runner(workspace)
        if runner is None:
            print("✗ No framework runner matched this repo.", file=sys.stderr)
            return 2

        tests = await runner.discover(workspace)
        print(f"→ Discovered {len(tests)} test(s) via '{runner.name}'.\n")

        classifications = [
            TestClassification(node_id=t.node_id, layer=heuristic_layer(t), heuristic_layer=heuristic_layer(t))
            for t in tests
        ]
        by_layer: dict[LayerId, list[str]] = defaultdict(list)
        for c in classifications:
            by_layer[c.layer].append(c.node_id)

        overall_pass = overall_fail = overall_skip = 0
        any_error = False
        for layer in LayerId.ordered():
            node_ids = by_layer.get(layer, [])
            if not node_ids:
                continue
            print(f"■ {layer.label} layer - {len(node_ids)} test(s) planned")

            def _on_event(tr: TestResult) -> None:
                print(f"    {_SYMBOL[tr.outcome]} {tr.node_id}")

            result = await runner.run(workspace, node_ids, layer, _on_event)
            overall_pass += result.passed
            overall_fail += result.failed
            overall_skip += result.skipped
            if result.error:
                any_error = True
                print(f"    ! layer error: {result.error}")
            print(f"  → {result.passed} passed, {result.failed} failed, {result.skipped} skipped "
                  f"({result.duration:.2f}s)\n")

        print("─" * 60)
        print(f"TOTAL: {overall_pass} passed, {overall_fail} failed, {overall_skip} skipped")
        verdict = "needs_human_review" if (overall_fail > 0 or any_error) else "auto_approve"
        print(f"RECOMMENDATION: {verdict}")
        return 1 if verdict == "needs_human_review" else 0


# Which Settings field holds the model name for each provider (for --model).
_MODEL_FIELD = {"openai": "openai_model", "mistral": "mistral_model", "cloudera": "cloudera_model"}


async def _llm_check(provider: str, model: str | None) -> int:
    """One cheap structured call + one free-text call against a provider/model,
    reporting which structured-output path it used and the token usage. Run it
    so a bad key or model name fails in seconds."""
    from pydantic import BaseModel

    from .config import get_settings
    from .llm.factory import build_client, resolve_target

    class _Probe(BaseModel):
        repo_kind: str
        reason: str

    settings = get_settings()
    update: dict[str, str] = {}
    if provider != "configured":
        update["llm_provider"] = provider
    effective = (update.get("llm_provider") or settings.llm_provider).lower()
    if model:
        field = _MODEL_FIELD.get(effective)
        if field is None:
            print(f"✗ --model is not supported for provider {effective!r}.", file=sys.stderr)
            return 2
        update[field] = model
    settings = settings.model_copy(update=update)

    client = build_client(settings)
    target = resolve_target(settings)
    if client is None or target is None:
        print(f"✗ provider {settings.llm_provider!r} has no usable client (missing API key?).", file=sys.stderr)
        return 2

    print(f"→ {target.provider} / {target.model} @ {target.base_url or 'default endpoint'}")
    try:
        probe = await client.structured(
            system="Classify the change. repo_kind is 'plain_service' or 'agentic'.",
            user="Diff: renamed a variable in a CRUD REST handler.",
            schema=_Probe,
        )
        path = "native structured outputs" if client._supports_parse else "JSON-mode fallback"
        print(f"✓ structured call ok via {path}: {probe.model_dump()} usage={client.last_usage}")
        text = await client.complete(system="Reply in one short sentence.", user="Say the check passed.")
        print(f"✓ free-text call ok: {text!r} usage={client.last_usage}")
    except Exception as exc:  # noqa: BLE001 - report any failure to the operator
        print(f"✗ call failed: {exc}", file=sys.stderr)
        return 1
    return 0


def _serve(host: str | None, port: int | None) -> int:
    """Launch the FastAPI app (single worker). Honors CDSW_APP_PORT on CML."""
    import uvicorn

    from .config import get_settings

    settings = get_settings()
    bind_host = host or settings.host
    bind_port = port or settings.resolved_port()
    print(f"→ Serving Agentic QA on http://{bind_host}:{bind_port}")
    uvicorn.run("agenticqa.main:app", host=bind_host, port=bind_port, workers=1, log_level="info")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agenticqa", description="Agentic QA testing-pyramid runner")
    sub = parser.add_subparsers(dest="command", required=True)

    run_local = sub.add_parser("run-local", help="Run the pyramid against a local repo path")
    run_local.add_argument("--path", required=True, help="Path to the target repo")
    run_local.add_argument("--bug", action="store_true", help="Inject the demo bug (INVENTORY_ORDERS_BUG=1)")

    serve = sub.add_parser("serve", help="Run the web app (dashboard + API)")
    serve.add_argument("--host", default=None, help="Bind host (default from settings)")
    serve.add_argument("--port", type=int, default=None, help="Bind port (default CDSW_APP_PORT or settings)")

    llm_check = sub.add_parser("llm-check", help="Smoke-test an LLM provider/model before relying on it")
    llm_check.add_argument(
        "--provider", choices=["configured", "openai", "mistral", "cloudera"], default="configured"
    )
    llm_check.add_argument("--model", default=None, help="Override that provider's model")

    args = parser.parse_args(argv)
    if args.command == "run-local":
        return asyncio.run(_run_local(args.path, args.bug))
    if args.command == "serve":
        return _serve(args.host, args.port)
    if args.command == "llm-check":
        return asyncio.run(_llm_check(args.provider, args.model))
    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
