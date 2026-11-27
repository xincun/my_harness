"""The whole task state: one JSON file per checkout, fingerprinted with git.

Design:
  * One active task per checkout. Parallel independent work uses `git worktree`
    (each worktree has its own .harness/.state), not custom file locks.
  * "Has the code changed since X?" is answered by a fingerprint built from git:
    HEAD + Git blob SHA-1s of dirty/untracked files (plus harness control files,
    so editing verify.py / project.json after verification invalidates it).
  * Completion = `task.py finish` passed on the current fingerprint. Nothing else.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from _common import (
    ROOT, STATE_DIR, TASKS_FILE, file_hash, git, is_code_file, list_repo_files,
    load_config, now, today,
)

TASK_FILE = STATE_DIR / "task.json"
# Never writable through agent edit tools (PreToolUse guard); also bound into the fingerprint.
PROTECTED = (".harness/scripts", ".harness/.state", ".claude/settings.json", ".codex/hooks.json",
             ".agents/hooks.json")
CONTROL_FILES = (".harness/project.json",)
CONTROL_DIRS = (".harness/scripts",)
CLOSED = ("completed", "partial", "failed")
TIER_ORDER = {"S": 0, "M": 1, "L": 2}
MAX_TRANSCRIPT_SCAN_BYTES = 4 * 1024 * 1024


class StateError(ValueError):
    pass


# ------------------------------------------------------------------ storage
def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def _lock():
    """Short exclusive lock around read-modify-write of task.json (hooks may race)."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / "task.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                try:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_UN)


def load() -> Optional[Dict[str, Any]]:
    try:
        value = json.loads(TASK_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise StateError(f"任务状态无法读取，不能据此判定完成：{TASK_FILE}: {exc}")
    if not isinstance(value, dict) or not value.get("id"):
        raise StateError(f"任务状态损坏：{TASK_FILE}")
    return value


@contextmanager
def edit():
    with _lock():
        task = load()
        if task is None:
            raise StateError("还没有任务；先运行 task.py start --summary ... --accept ...")
        yield task
        task["updated_at"] = now()
        atomic_json(TASK_FILE, task)


def _transcript_size(path: Optional[str]) -> int:
    if not path:
        return 0
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def bind_transcript(task: Dict[str, Any], path: Optional[str], reset_offset: bool = False) -> None:
    if not path:
        return
    existing = task.get("transcript")
    if reset_offset or not isinstance(existing, dict) or existing.get("path") != path:
        offset = _transcript_size(path) if reset_offset else 0
        task["transcript"] = {"path": path, "offset": offset}


def new_task(
    fp: Optional[Dict[str, Any]] = None,
    session_id: str = "manual",
    tier: str = "M",
    transcript_path: Optional[str] = None,
) -> Dict[str, Any]:
    tid = uuid.uuid4().hex[:12]
    base = fp or fingerprint()
    task: Dict[str, Any] = {
        "id": tid,
        "session_id": session_id,
        "owner_confirmed": False,
        "tier": tier if tier in TIER_ORDER else "M",
        "status": "idle",
        "summary": "",
        "criteria": [],
        "started_at": now(),
        "base": base,
        "verify": None,
        "verify_runs": 0,
        "closed": None,
        "skips": {},
        "blocks": 0,
        "block_reasons": [],
        "transcript": None,
    }
    bind_transcript(task, transcript_path, reset_offset=True)
    return task


def _last_human_turn_offset(path: str) -> int:
    """Byte offset of the most recent human turn line in a JSONL transcript (0 if none)."""
    p = Path(path)
    if not p.is_file():
        return 0
    try:
        size = p.stat().st_size
        start = max(0, size - MAX_TRANSCRIPT_SCAN_BYTES)
        with p.open("rb") as stream:
            stream.seek(start)
            raw = stream.read()
    except OSError:
        return 0
    pos = start
    last_offset = start
    found = False
    first = True
    for raw_line in raw.splitlines(keepends=True):
        line_start = pos
        pos += len(raw_line)
        if first and start > 0:
            first = False
            continue
        first = False
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped.decode("utf-8", errors="ignore"))
        except ValueError:
            continue
        if isinstance(obj, dict) and _is_human_turn(obj):
            last_offset = line_start
            found = True
    return last_offset if found else 0


def claim_writer_session(session_id: Optional[str], transcript_path: Optional[str]) -> None:
    """Re-bind an unconfirmed open task to the session that actually performs file writes."""
    sid = (session_id or "").strip()
    t_path = (transcript_path or "").strip() or None
    if not sid and not t_path:
        return
    with _lock():
        task = load()
        if task is None or (task.get("closed") or {}).get("status") in CLOSED:
            return
        existing_sid = task.get("session_id") or "manual"
        existing_t = (task.get("transcript") or {}).get("path")
        unconfirmed = not bool(task.get("owner_confirmed"))
        if not unconfirmed and existing_sid != "manual" and existing_t:
            return
        changed = False
        if sid and (unconfirmed or existing_sid == "manual") and existing_sid != sid:
            task["session_id"] = sid
            changed = True
            if t_path:
                task["transcript"] = {"path": t_path, "offset": _last_human_turn_offset(t_path)}
        elif t_path and t_path != existing_t:
            task["transcript"] = {"path": t_path, "offset": _last_human_turn_offset(t_path)}
            changed = True
        if not task.get("owner_confirmed"):
            task["owner_confirmed"] = True
            changed = True
        if changed:
            task["updated_at"] = now()
            atomic_json(TASK_FILE, task)


def ensure(session_id: str = "manual", transcript_path: Optional[str] = None) -> Dict[str, Any]:
    """SessionStart: resume an open task, otherwise start a fresh idle one at the current tree."""
    with _lock():
        task = load()
        if task and (task.get("closed") or {}).get("status") not in CLOSED:
            owner = task.get("session_id") or "manual"
            occupied = bool(task.get("summary")) or bool(changed_files(task.get("base") or {}, fingerprint()))
            if owner != "manual" and session_id != "manual" and session_id != owner and occupied:
                return task  # another session owns active/dirty work; never clobber its identity or transcript
            if session_id != "manual" or owner == "manual":
                task["session_id"] = session_id
            bind_transcript(task, transcript_path, reset_offset=not bool(task.get("summary")))
            atomic_json(TASK_FILE, task)
            return task  # unfinished work (active / pending) carries over
        task = new_task(session_id=session_id, transcript_path=transcript_path)
        atomic_json(TASK_FILE, task)
        return task


def ratchet_tier(current: str, requested: Optional[str]) -> str:
    cur = current if current in TIER_ORDER else "M"
    if not requested:
        return cur
    if requested not in TIER_ORDER:
        raise StateError(f"无效的任务档位：{requested}（可选 S / M / L）")
    if TIER_ORDER[requested] < TIER_ORDER[cur]:
        raise StateError(f"单向棘轮：执行中途只能升档（{cur} → M/L），禁止降档为 {requested}")
    return requested


# -------------------------------------------------------------- fingerprint
def _tracked(rel: str, cfg: Dict[str, Any]) -> bool:
    return rel in CONTROL_FILES or rel.startswith(tuple(d + "/" for d in CONTROL_DIRS)) or is_code_file(rel, cfg)


def _secret(rel: str) -> bool:
    parts = Path(rel).parts
    return any(p.startswith(".env") or p in ("__pycache__", ".pytest_cache") for p in parts) or rel.endswith((".pem", ".key", ".pyc"))


def fingerprint() -> Dict[str, Any]:
    """{"id", "head", "files"}: files = Git blob SHA-1s of tracked paths that differ
    from HEAD (or every tracked file outside git), plus harness control files always."""
    cfg = load_config()
    head = (git("rev-parse", "HEAD") or "").strip()
    status = git("status", "--porcelain", "-z", "--untracked-files=all")
    if status is None:
        paths = list_repo_files()
    else:
        paths, entries, i = [], status.split("\0"), 0
        while i < len(entries):
            entry = entries[i]
            if len(entry) > 3:
                paths.append(entry[3:])
                if "R" in entry[:2] or "C" in entry[:2]:
                    i += 1
            i += 1
    for directory in CONTROL_DIRS:
        root_dir = ROOT / directory
        if root_dir.exists():
            paths += [p.relative_to(ROOT).as_posix() for p in root_dir.rglob("*")
                      if p.is_file() and "__pycache__" not in p.parts]
    paths += list(CONTROL_FILES)
    files = {}
    for rel in sorted(set(paths)):
        if rel and not _secret(rel) and _tracked(rel, cfg):
            files[rel] = file_hash(rel) or "deleted"
    digest = hashlib.sha256(json.dumps({"head": head, "files": files}, sort_keys=True).encode()).hexdigest()
    return {"id": digest[:16], "head": head, "files": files}


def code_fingerprint_id(fp: Dict[str, Any]) -> str:
    """Hash of HEAD + project code files only (excludes harness control files)."""
    ctrl_prefixes = tuple(d + "/" for d in CONTROL_DIRS)
    code_files = {
        rel: oid for rel, oid in (fp.get("files") or {}).items()
        if rel not in CONTROL_FILES and not rel.startswith(ctrl_prefixes)
    }
    payload = {"head": fp.get("head") or "", "files": code_files}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def _control_files_map(snap: Dict[str, Any]) -> Dict[str, str]:
    ctrl_prefixes = tuple(d + "/" for d in CONTROL_DIRS)
    return {
        rel: oid for rel, oid in (snap.get("files") or {}).items()
        if rel in CONTROL_FILES or rel.startswith(ctrl_prefixes)
    }


def _blob_at(snap: Dict[str, Any], rel: str, use_disk_if_clean: bool = False) -> str:
    recorded = (snap.get("files") or {}).get(rel)
    if recorded is not None:
        return recorded
    if use_disk_if_clean:
        return file_hash(rel) or "deleted"
    head = snap.get("head") or ""
    if head:
        oid = (git("rev-parse", "--verify", "-q", f"{head}:{rel}") or "").strip()
        return oid or "deleted"
    return "deleted"


def changed_files(base: Dict[str, Any], current: Dict[str, Any]) -> List[str]:
    """Project files whose content differs between two fingerprints (control files excluded)."""
    names = set(base.get("files", {})) | set(current.get("files", {}))
    if base.get("head") and current.get("head") and base["head"] != current["head"]:
        names |= set((git("diff", "--name-only", base["head"], current["head"]) or "").splitlines())
    cfg = load_config()
    out = []
    for rel in names:
        if rel in CONTROL_FILES or rel.startswith(tuple(d + "/" for d in CONTROL_DIRS)) or not is_code_file(rel, cfg):
            continue
        old = _blob_at(base, rel, use_disk_if_clean=False)
        new = _blob_at(current, rel, use_disk_if_clean=True)
        if old != new:
            out.append(rel)
    return sorted(out)


def same_tree(snap_a: Optional[Dict[str, Any]], snap_b: Dict[str, Any]) -> bool:
    """True iff snap_a and snap_b have identical tracked code and control file contents,
    even when HEAD advanced via a pure `git commit` with zero content edits."""
    if not isinstance(snap_a, dict) or not snap_a.get("id"):
        return False
    if snap_a["id"] == snap_b["id"]:
        return True
    if not (snap_a.get("head") and snap_b.get("head") and snap_a["head"] != snap_b["head"]):
        return False
    return _control_files_map(snap_a) == _control_files_map(snap_b) and not changed_files(snap_a, snap_b)


# ------------------------------------------------------------------ verdict
def gate_active(task: Dict[str, Any], name: str, cfg: Optional[Dict[str, Any]] = None) -> bool:
    cfg = cfg or load_config()
    return bool((cfg.get("gates") or {}).get(name, True)) and name not in (task.get("skips") or {})


def verified(task: Dict[str, Any], fp: Dict[str, Any]) -> bool:
    v = task.get("verify") or {}
    if not v.get("ok"):
        return False
    if v.get("fp") != fp["id"] and not same_tree(v.get("snap"), fp):
        return False
    logs = v.get("logs")
    if logs and not (ROOT / logs).exists():
        return False
    return True


def assess(task: Dict[str, Any], fp: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    fp = fp or fingerprint()
    cfg = load_config()
    changes = changed_files(task.get("base") or {}, fp)
    closed = task.get("closed") or {}
    is_verified = verified(task, fp)
    reasons: List[str] = []
    closed_matches = bool(closed and (closed.get("fp") == fp["id"] or same_tree(closed.get("snap"), fp)))
    if closed_matches:
        if closed.get("status") == "completed" and gate_active(task, "verify", cfg) and not is_verified:
            status = "active"
            reasons.append("校验凭据失效或日志丢失，需重新运行 verify.py")
        else:
            status = closed["status"]
    elif not task.get("summary"):
        status = "active" if changes else "idle"
        if changes:
            reasons.append("代码有改动但还没定义任务：task.py start --tier S|M|L --summary ... --accept ...，完成后 task.py finish")
    else:
        status = "active"
        if not gate_active(task, "verify", cfg):
            is_verified = True
        if not gate_active(task, "learn", cfg) and is_verified:
            status = "completed"  # learn gate off: a fresh verification is the whole bar
        else:
            if closed.get("status") == "pending":
                reasons.append("等待期间代码发生变动，需重新校验并 finish")
            elif closed:
                reasons.append(f"上次 finish（{closed['status']}）之后代码又变了")
            reasons.append("运行 task.py finish --covers \"C1=<证据>\" ... 完成校验与记录"
                           "（等待外部输入用 task.py pause \"<原因>\"；无法完成用 --outcome partial/failed --friction \"<原因>\"）")
    completed = status == "completed"
    allow = status in ("idle", "completed", "pending", "partial", "failed")
    return {
        "task_id": task["id"],
        "tier": task.get("tier", "M"),
        "summary": task.get("summary"),
        "status": status,
        "completed": completed,
        "allow_turn_end": allow,
        "verified": is_verified,
        "changed_files": changes,
        "criteria": task.get("criteria", []),
        "reasons": reasons,
        "fingerprint": fp["id"],
    }


# ------------------------------------------------ evolution & telemetry log
WRITE_OR_SHELL_TOOLS = {
    "edit_file", "write_file", "run_command", "run_workflow",
    "Edit", "Write", "MultiEdit", "NotebookEdit", "Bash",
    "apply_patch", "shell", "local_shell_call", "custom_tool_call",
}


def _iter_transcript_objects(path: Path, offset: int = 0) -> Optional[List[Dict[str, Any]]]:
    if not path.is_file():
        return None
    try:
        size = path.stat().st_size
        start = max(0, min(int(offset), size))
        skip_partial = False
        if size - start > MAX_TRANSCRIPT_SCAN_BYTES:
            start = size - MAX_TRANSCRIPT_SCAN_BYTES
            skip_partial = True
        with path.open("rb") as stream:
            stream.seek(start)
            raw = stream.read()
    except (OSError, ValueError):
        return None
    lines = raw.splitlines()
    if skip_partial and lines:
        lines = lines[1:]
    objs: List[Dict[str, Any]] = []
    for b_line in lines:
        line = b_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line.decode("utf-8", errors="ignore"))
        except ValueError:
            continue
        if isinstance(obj, dict):
            objs.append(obj)
    return objs


def _extract_tool_names(obj: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    # Antigravity transcript.jsonl
    if isinstance(obj.get("tool_calls"), list):
        for tc in obj["tool_calls"]:
            if isinstance(tc, dict):
                names.append(str(tc.get("name") or ""))
        return names
    # Claude Code transcript.jsonl
    msg = obj.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), list):
        for item in msg["content"]:
            if isinstance(item, dict) and item.get("type") == "tool_use":
                names.append(str(item.get("name") or ""))
        return names
    # OpenAI Codex rollout JSONL
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    ev_type = obj.get("type") or payload.get("type")
    if ev_type in ("function_call", "custom_tool_call", "local_shell_call"):
        names.append(str(obj.get("name") or payload.get("name") or ev_type))
    return names


def _is_human_turn(obj: Dict[str, Any]) -> bool:
    t = obj.get("type")
    # Antigravity
    if t == "USER_INPUT":
        return obj.get("source") != "SYSTEM"
    # Claude Code
    if t == "user":
        msg = obj.get("message")
        content = msg.get("content") if isinstance(msg, dict) else obj.get("content")
        if isinstance(content, str):
            return bool(content.strip())
        if isinstance(content, list):
            return any(isinstance(b, dict) and b.get("type") == "text" for b in content)
        return False
    # Codex
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    return t == "user_message" or payload.get("type") == "user_message"


def transcript_has_write_or_shell(transcript_path: Optional[str], since_last_user: bool = True) -> Optional[bool]:
    """Return False iff the scanned transcript slice invoked zero file-write and zero shell tools."""
    if not transcript_path:
        return None
    objs = _iter_transcript_objects(Path(transcript_path), offset=0)
    if objs is None:
        return None
    start_idx = 0
    if since_last_user:
        for i in range(len(objs) - 1, -1, -1):
            if _is_human_turn(objs[i]):
                start_idx = i
                break
    for obj in objs[start_idx:]:
        for name in _extract_tool_names(obj):
            if name in WRITE_OR_SHELL_TOOLS:
                return True
    return False


def collect_transcript_metrics(transcript: Optional[Dict[str, Any]]) -> Dict[str, Optional[int]]:
    empty: Dict[str, Optional[int]] = {
        "tool_calls": None,
        "input_tokens": None,
        "cache_read_tokens": None,
        "output_tokens": None,
        "human_interventions": None,
    }
    if not isinstance(transcript, dict) or not transcript.get("path"):
        return empty
    objs = _iter_transcript_objects(Path(transcript["path"]), offset=int(transcript.get("offset", 0)))
    if not objs:
        return empty

    calls = 0
    human = 0
    saw_human_schema = False
    in_tok = 0
    cache_tok = 0
    out_tok = 0
    saw_tokens = False

    for obj in objs:
        calls += len(_extract_tool_names(obj))
        if obj.get("type") is not None:
            saw_human_schema = True
        if _is_human_turn(obj):
            human += 1

        # Antigravity step-level token fields
        if any(isinstance(obj.get(k), int) for k in ("input_tokens", "cache_read_tokens", "output_tokens")):
            saw_tokens = True
            in_tok += int(obj.get("input_tokens") or 0)
            cache_tok += int(obj.get("cache_read_tokens") or 0)
            out_tok += int(obj.get("output_tokens") or 0)
            continue

        # Claude Code message.usage
        msg = obj.get("message")
        usage = msg.get("usage") if isinstance(msg, dict) and isinstance(msg.get("usage"), dict) else obj.get("usage")
        if isinstance(usage, dict) and any(isinstance(usage.get(k), int) for k in ("input_tokens", "output_tokens")):
            saw_tokens = True
            in_tok += int(usage.get("input_tokens") or 0)
            cache_tok += int(usage.get("cache_read_input_tokens") or usage.get("cache_read_tokens") or 0)
            out_tok += int(usage.get("output_tokens") or 0)
            continue

        # Codex token_count
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
        last_u = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
        if last_u and any(isinstance(last_u.get(k), int) for k in ("input_tokens", "output_tokens")):
            saw_tokens = True
            in_tok += int(last_u.get("input_tokens") or 0)
            cache_tok += int(last_u.get("cached_input_tokens") or 0)
            out_tok += int(last_u.get("output_tokens") or 0)

    return {
        "tool_calls": calls,
        "input_tokens": in_tok if saw_tokens else None,
        "cache_read_tokens": cache_tok if saw_tokens else None,
        "output_tokens": out_tok if saw_tokens else None,
        "human_interventions": human if saw_human_schema else None,
    }


def count_transcript_tool_calls(transcript: Optional[Dict[str, Any]]) -> Optional[int]:
    return collect_transcript_metrics(transcript)["tool_calls"]


def load_tasks() -> List[Dict[str, Any]]:
    if not TASKS_FILE.exists():
        return []
    out = []
    for line in TASKS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def since_last_evolve(tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    idx = max((i for i, t in enumerate(tasks) if t.get("type") == "evolve"), default=-1)
    return tasks[idx + 1:]


def append_task_record(entry: Dict[str, Any]) -> None:
    TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    previous = load_tasks()
    if previous and entry.get("task_id") and previous[-1].get("task_id") == entry["task_id"] and previous[-1].get("outcome") == entry.get("outcome"):
        last = previous[-1]
        same = all(last.get(k) == entry.get(k) for k in ("summary", "type", "friction", "learned", "modules", "criteria"))
        if same:
            return  # byte-identical idempotence
        raw_lines = [ln for ln in TASKS_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
        raw_lines[-1] = json.dumps(entry, ensure_ascii=False)
        fd, name = tempfile.mkstemp(prefix="tasks.jsonl.", suffix=".tmp", dir=str(TASKS_FILE.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(raw_lines) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, TASKS_FILE)
        finally:
            if os.path.exists(name):
                os.unlink(name)
        return
    with TASKS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def print_stats() -> int:
    tasks = load_tasks()
    recent = since_last_evolve(tasks)
    evolves = [t for t in tasks if t.get("type") == "evolve"]
    print(f"任务总数：{len([t for t in tasks if t.get('type') != 'evolve'])} ｜ 进化次数：{len(evolves)}"
          f" ｜ 上次进化：{evolves[-1]['date'] if evolves else '从未'}")
    print(f"自上次进化以来：{len(recent)} 个任务")
    if not recent:
        return 0
    print("  类型：", dict(Counter(t.get("type") for t in recent)))
    print("  档位：", dict(Counter(t.get("tier", "M") for t in recent)))
    print("  结果：", dict(Counter(t.get("outcome") for t in recent)))
    mods = Counter(m for t in recent for m in t.get("modules", []))
    if mods:
        print("  高频模块：", ", ".join(f"{m}×{n}" for m, n in mods.most_common(8)))
    blocks = sum((t.get("metrics") or {}).get("stop_blocks") or 0 for t in recent)
    v_runs = [int((t.get("metrics") or {}).get("verify_runs") or 0) for t in recent]
    t_calls = [(t.get("metrics") or {}).get("tool_calls") for t in recent]
    valid_calls = [int(c) for c in t_calls if isinstance(c, int)]
    in_toks = [int((t.get("metrics") or {}).get("input_tokens")) for t in recent
               if isinstance((t.get("metrics") or {}).get("input_tokens"), int)]
    out_toks = [int((t.get("metrics") or {}).get("output_tokens")) for t in recent
                if isinstance((t.get("metrics") or {}).get("output_tokens"), int)]
    humans = [int((t.get("metrics") or {}).get("human_interventions")) for t in recent
              if isinstance((t.get("metrics") or {}).get("human_interventions"), int)]
    telemetry_parts = [f"Stop 拦截累计 {blocks} 次", f"平均校验 {round(sum(v_runs) / len(v_runs), 1)} 次/任务"]
    if valid_calls:
        telemetry_parts.append(f"平均工具步数 {round(sum(valid_calls) / len(valid_calls), 1)} 步/任务")
    if in_toks:
        avg_in_k = round(sum(in_toks) / len(in_toks) / 1000, 1)
        avg_out_k = round(sum(out_toks) / len(out_toks) / 1000, 1) if out_toks else 0.0
        telemetry_parts.append(f"平均 Token 新入 {avg_in_k}K / 输出 {avg_out_k}K")
    if humans:
        telemetry_parts.append(f"平均人工介入 {round(sum(humans) / len(humans), 1)} 轮")
    print("  轨迹遥测：" + " ｜ ".join(telemetry_parts))
    frictions = [(t["date"], t["friction"]) for t in recent if t.get("friction") and t["friction"] != "none"]
    if frictions:
        print("  摩擦点：")
        for d, f in frictions:
            print(f"    - [{d}] {f}")
    skipped = [(t.get("date", today()), g, r) for t in recent for g, r in (t.get("gates_skipped") or {}).items()]
    if skipped:
        print("  跳过关卡：")
        for d, g, r in skipped:
            print(f"    - [{d}] {g}：{r}")
    return 0
