#!/usr/bin/env python3
"""Stop hook: prevents claiming victory or prematurely ending without verification.

Supports:
  - Antigravity lifecycle (continuationActive & ExecutorTerminationReason)
  - Claude Code / Codex Stop hooks (stop_hook_active)
  - Manual verification check: `stop_gate.py --check`
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _boot import bootstrap  # noqa: E402

MAX_BLOCKS = 3
AGY_TERMINAL_REASONS = {
    "MAX_INVOCATIONS",
    "MAX_FORCED_INVOCATIONS",
    "MAX_TOKEN_BUDGET_EXCEEDED",
    "ERROR",
    "USER_CANCELED",
    "TERMINAL_STEP_TYPE",
    "TERMINAL_CUSTOM_HOOK",
    "INJECTED_RESPONSE",
}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--task", help="task id (optional compatibility arg)")
    args = ap.parse_args()

    if args.check:
        hook, active = {}, True
    else:
        hook, active = bootstrap(allow_payload_for_agy={"decision": "allow"})
    if not active:
        return 0

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from _common import emit, hook_transcript_path, is_antigravity_hook
    from _task import (
        StateError, assess, bind_transcript, edit, ensure, load,
        transcript_has_write_or_shell,
    )

    agy = is_antigravity_hook(hook)
    forced_stop = bool(hook.get("stop_hook_active") or hook.get("continuationActive")) or (
        agy and hook.get("terminationReason") in AGY_TERMINAL_REASONS
    )

    try:
        sid = hook.get("session_id") or hook.get("conversationId") or ""
        t_path = hook_transcript_path(hook)
        task = load() or ensure(session_id=sid or "manual", transcript_path=t_path)
        owner = task.get("session_id") or "manual"
        is_foreign_session = bool(sid and owner != "manual" and sid != owner)
        if t_path and not (task.get("transcript") or {}).get("path") and not is_foreign_session:
            with edit() as t:
                bind_transcript(t, t_path, reset_offset=False)
                task = dict(t)

        report = assess(task)
        if args.check:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report["completed"] else 1

        if report["allow_turn_end"]:
            try:
                import codegraph
                codegraph.sync(timeout=30)
            except Exception:
                pass
            emit(hook, {"decision": "allow"}, None)
            return 0

        # Foreign session (parallel window or read-only subagent): never block it on another session's task.
        if is_foreign_session:
            emit(hook, {"decision": "allow"}, None)
            return 0

        # Antigravity background tasks (async build/test/subagent) still running: allow turn pause to
        # await completion wakeup without counting a block; gate enforces once fullyIdle becomes True.
        if agy and hook.get("fullyIdle") is False:
            emit(hook, {"decision": "allow"}, None)
            return 0

        # Pure read-only turn with no active task (0 file-write & 0 shell tools): mathematically cannot have dirtied repo.
        if not task.get("summary") and t_path and transcript_has_write_or_shell(t_path, since_last_user=True) is False:
            emit(hook, {"decision": "allow"}, None)
            return 0

        prev_blocks = int(task.get("blocks") or 0)
        if forced_stop or prev_blocks >= MAX_BLOCKS:
            emit(hook, {"decision": "allow"}, None)
            return 0

        blocks = prev_blocks + 1
        with edit() as t:
            t["blocks"] = blocks
            reasons_log = list(t.get("block_reasons") or [])
            summary_reason = (report["reasons"][0] if report["reasons"] else "未通过门禁").split("（")[0].strip()[:90]
            if summary_reason not in reasons_log and len(reasons_log) < 5:
                reasons_log.append(summary_reason)
                t["block_reasons"] = reasons_log

        verify_active = report.get("status") == "active" and (not report.get("verified"))
        hint_verify = "需运行 verify.py 校验；" if verify_active else ""
        reason = ("[harness] 任务尚未通过门禁：\n- " + "\n- ".join(report["reasons"])
                  + f"\n{hint_verify}完成请参照 learn.md 并运行 task.py finish；等待外部输入用 task.py pause \"<原因>\"。")
        decision = "continue" if agy else "block"
        emit(hook, {"decision": decision, "reason": reason}, {"decision": decision, "reason": reason})
        return 0
    except (StateError, OSError) as exc:
        if args.check:
            print(json.dumps({"completed": False, "status": "error", "reason": str(exc)}, ensure_ascii=False))
            return 2
        reason = f"[harness] 状态损坏，阻止结束（fail-closed）：{exc}"
        emit(hook, {"decision": "continue", "reason": reason}, {"decision": "block", "reason": reason})
        return 2


if __name__ == "__main__":
    sys.exit(main())
