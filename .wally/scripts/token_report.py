#!/usr/bin/env python3
"""Render the current task's token usage into its 00-overview.md (Zero-Hook offline mode).

Run once from the project root during SOP Commit preparation, before git add:

    python3 .wally/scripts/token_report.py

Zero-Hook architecture:
- Scans local IDE session logs directly using (repo_path, git_branch, task time window):
  * CodeBuddy IDE: CodeBuddyExtension/Data/.../history/<md5(repo_path)>/*/index.json
  * CodeBuddy CLI: ~/.codebuddy/projects/<dashed-repo-path>/*.jsonl
  * Codex:         $CODEX_HOME/{sessions,archived_sessions}/**/*.jsonl (token_usage_record)
  * Claude Code:   ~/.claude/projects/<encoded-repo-path>/*.jsonl
- Still merges legacy `.wally/plans/<task>/token.json` if present.
- Uses ~/.wally/wally-init/token_claims.json to prevent cross-task double counting.
- Cursor does not persist per-turn token counts to local disk; in zero-hook mode it is
  explicitly reported as unsupported rather than zero.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any
from urllib.parse import unquote

sys.dont_write_bytecode = True

START = "<!-- TOKEN_USAGE_START -->"
END = "<!-- TOKEN_USAGE_END -->"
TOKEN_FILE_NAME = "token.json"

# Kept inline (not imported from _token_common) because this script is copied
# standalone into .codebuddy/scripts/ and .codex/scripts/ without a hooks-dir import.
CLIENT_CODEBUDDY = "codebuddy"
CLIENT_CURSOR = "cursor"
CLIENT_CODEX = "codex"
CLIENT_CLAUDE = "claude"
CLIENT_ANTIGRAVITY = "antigravity"
CODEBUDDY_SOURCES = ("ide_index", "cli_jsonl")


def as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def as_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def token_work_disabled(branch: str) -> bool:
    name = (branch or "").strip()
    if name in ("master", "main"):
        return True
    return name == "release" or name.startswith("release/")


def git_branch(repo: Path) -> str:
    try:
        return (
            subprocess.check_output(
                ["git", "branch", "--show-current"],
                cwd=str(repo),
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            .decode("utf-8", errors="replace")
            .strip()
        )
    except Exception:
        return ""


def find_repo(start: Path) -> Path | None:
    cur = start.resolve()
    while True:
        if (cur / ".wally").is_dir():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def find_overview(repo: Path, branch: str) -> Path | None:
    candidates = []
    for path in (repo / ".wally" / "plans").glob("*/00-overview.md"):
        if path.parent.name.startswith(("_", ".")):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        match = re.search(r"\|\s*(?:Branch|\u5206\u652f)\s*\|\s*`?([^`\n\r|]+)`?\s*\|", text)
        if match and match.group(1).strip() == branch:
            candidates.append(path)
    if not candidates:
        return None
    candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return candidates[0]


def load_requests(path: Path) -> list[dict]:
    try:
        store = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    requests = store.get("requests") if isinstance(store, dict) else None
    if not isinstance(requests, list):
        return []
    selected = [item for item in requests if isinstance(item, dict)]
    selected.sort(
        key=lambda item: (as_int(item.get("started_at")), item.get("request_id", ""))
    )
    return selected


def format_time(value: Any) -> str:
    number = as_int(value)
    if not number:
        return "—"
    # IDE/CLI timestamps are milliseconds since epoch.
    if number > 10_000_000_000:
        number /= 1000
    try:
        return datetime.fromtimestamp(number).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return str(value)


def markdown_prompt(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "_No prompt captured_"
    return (
        text.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "<br>")
    )


def format_credit(value: float) -> str:
    return f"{value:.2f}" if value else "—"


def client_label(item: dict) -> str:
    """Resolve the client for a record, tolerating pre-`client` CodeBuddy rows."""
    client = str(item.get("client") or "").strip()
    if client == CLIENT_CURSOR:
        return "Cursor"
    if client == CLIENT_CLAUDE:
        return "Claude"
    if client == CLIENT_ANTIGRAVITY:
        return "Antigravity"
    if client == CLIENT_CODEX:
        if item.get("agent_type") == "guardian":
            return "Codex / guardian approval agent"
        return "Codex / subagent" if item.get("agent_kind") == "subagent" else "Codex / main session"
    if client == CLIENT_CODEBUDDY or item.get("source") in CODEBUDDY_SOURCES:
        return "CodeBuddy"
    return "—"


def _usage(item: dict) -> dict:
    usage = item.get("usage")
    return usage if isinstance(usage, dict) else {}


def record_client(item: dict) -> str:
    """Client identity. CodeBuddy rows written before ``client`` existed keep only ``source``."""
    client = str(item.get("client") or "").strip()
    if client in (CLIENT_CURSOR, CLIENT_CODEX, CLIENT_CODEBUDDY, CLIENT_CLAUDE):
        return client
    if item.get("source") in CODEBUDDY_SOURCES:
        return CLIENT_CODEBUDDY
    return client or str(item.get("source") or "")


def _same_codebuddy_run(previous: dict, item: dict) -> bool:
    """True when two ledger rows are consecutive steps of one user prompt."""
    if record_client(previous) != record_client(item) or record_client(item) == CLIENT_CURSOR:
        return False
    prompt = str(item.get("prompt") or "").strip()
    if not prompt or prompt != str(previous.get("prompt") or "").strip():
        return False
    return str(item.get("session_id") or "") == str(previous.get("session_id") or "")


def rollup_turns(requests: list[dict]) -> list[dict]:
    """Collapse the per-request ledger into one row per user turn.

    Cursor is already one ``generation_id`` and must not be summed. Codex model
    calls that share a thread and ``root_turn_id`` are one turn. CodeBuddy has
    no turn id, so a contiguous run with the same session and prompt is one turn.
    Each of those calls reports its own final usage, so the turn total is a sum.
    """
    groups: list[list[dict]] = []
    codex_groups: dict[tuple, list[dict]] = {}
    for item in requests:
        if item.get("client") == CLIENT_CURSOR:
            groups.append([item])
            continue
        root_turn = str(item.get("root_turn_id") or "")
        if item.get("client") == CLIENT_CODEX and root_turn:
            key = (
                str(item.get("session_id") or ""),
                str(item.get("thread_id") or ""),
                str(item.get("agent_kind") or ""),
                str(item.get("agent_type") or ""),
                root_turn,
            )
            bucket = codex_groups.get(key)
            if bucket is None:
                bucket = []
                codex_groups[key] = bucket
                groups.append(bucket)
            bucket.append(item)
            continue
        previous = groups[-1][-1] if groups else None
        if previous is not None and _same_codebuddy_run(previous, item):
            groups[-1].append(item)
            continue
        groups.append([item])
    return [_merge_turn(group) for group in groups]


def _merge_turn(group: list[dict]) -> dict:
    if len(group) == 1:
        return group[0]
    usage = {
        "input_tokens": 0,
        "uncached_input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "credit": 0.0,
    }
    reasoning = None
    models: list[str] = []
    prompt = ""
    started = None
    for item in group:
        raw = _usage(item)
        for key in usage:
            if key == "credit":
                usage[key] += as_float(raw.get(key))
            else:
                usage[key] += as_int(raw.get(key))
        if "reasoning_output_tokens" in raw:
            reasoning = as_int(reasoning) + as_int(raw.get("reasoning_output_tokens"))
        model = str(item.get("model") or "").strip()
        if model and model not in models:
            models.append(model)
        if not prompt and str(item.get("prompt") or "").strip():
            prompt = str(item.get("prompt") or "")
        stamp = as_int(item.get("started_at"))
        if stamp and (started is None or stamp < started):
            started = stamp
    if reasoning is not None:
        usage["reasoning_output_tokens"] = reasoning
    merged = dict(group[0])
    merged["prompt"] = prompt or group[0].get("prompt") or ""
    merged["model"] = " / ".join(models) if models else group[0].get("model")
    if started is not None:
        merged["started_at"] = started
    merged["usage"] = usage
    merged["_calls"] = len(group)
    return merged


def render(requests: list[dict], token_rel: str, collection: dict | None = None,
           warning: str = "") -> str:
    rows = []
    totals: dict[str, float] = {
        "input_tokens": 0,
        "uncached_input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
        "total_tokens": 0,
        "credit": 0.0,
    }
    turns = rollup_turns(requests)
    for index, item in enumerate(turns, 1):
        usage = _usage(item)
        for key in totals:
            if key == "credit":
                if item.get("client") not in (CLIENT_CODEX, CLIENT_CLAUDE):
                    totals[key] += as_float(usage.get(key))
            else:
                totals[key] += as_int(usage.get(key))
        prompt = markdown_prompt(item.get("prompt"))
        calls = as_int(item.get("_calls"))
        if calls > 1:
            prompt += f"<br>_Aggregated {calls} model calls for this turn_"
        raw_sid = str(item.get("session_id") or "").strip().replace("|", "\\|")
        sid_cell = f"`{raw_sid}`" if raw_sid else "—"
        rows.append(
            "| {idx} | {client} | {sid} | {time} | {prompt} | `{model}` | {inp:,} | "
            "{miss:,} | {read:,} | {write:,} | {out:,} | {reasoning} | {total:,} | {credit} |\n".format(
                idx=index,
                client=client_label(item),
                sid=sid_cell,
                time=format_time(item.get("started_at")),
                prompt=prompt,
                model=str(item.get("model") or "unknown").replace("|", "\\|"),
                inp=as_int(usage.get("input_tokens")),
                miss=as_int(usage.get("uncached_input_tokens")),
                read=as_int(usage.get("cache_read_tokens")),
                write=as_int(usage.get("cache_write_tokens")),
                out=as_int(usage.get("output_tokens")),
                reasoning=(f'{as_int(usage["reasoning_output_tokens"]):,}'
                           if "reasoning_output_tokens" in usage else "—"),
                total=as_int(usage.get("total_tokens")),
                credit=("—" if item.get("client") in (CLIENT_CODEX, CLIENT_CLAUDE, CLIENT_ANTIGRAVITY)
                        else format_credit(as_float(usage.get("credit")))),
            )
        )

    if not rows:
        rows.append("| _No records collected_ | — | — | — | — | — | — | — | — | — | — | — | — | — |\n")
    else:
        summary = f"Records: {len(turns)} turns"
        if len(turns) != len(requests):
            summary += f"(model requests {len(requests)})"
        rows.append(
            "| **Total** | — | — | — | **{}** | — | {:,} | {:,} | {:,} | {:,} | "
            "{:,} | {:,} | **{:,}** | **{}** |\n".format(
                summary,
                int(totals["input_tokens"]),
                int(totals["uncached_input_tokens"]),
                int(totals["cache_read_tokens"]),
                int(totals["cache_write_tokens"]),
                int(totals["output_tokens"]),
                int(totals["reasoning_output_tokens"]),
                int(totals["total_tokens"]),
                format_credit(totals["credit"]),
            )
        )

    detail_note = (
        ""
        if (collection or {}).get("mode") == "offline"
        else f"Per-request details are in this task's `{token_rel}`; do not commit it."
    )
    return (
        "{start}\n"
        "| # | Client | Session | Time | Prompt | Model | Total input | Uncached input | Cache read | "
        "Cache write | Output | of which reasoning | Tokens | Credit |\n"
        "|---|--------|---------|------|--------|------|----------|------------|--------|"
        "--------|------|----------------|--------|--------|\n"
        "{rows}"
        "\n{health}\n"
        "> Accounting: `Total input = Uncached input + Cache read + Cache write`; "
        "`Tokens = Total input + Output`; reasoning is part of output and is not counted twice. {detail_note}\n"
        "> Granularity: one row = one user conversation turn, matching one Cursor `generation_id`. "
        "Cursor reports whole-turn cumulative usage, already deduplicated by maximum during collection; do not sum it again. "
        "Group Codex by thread and `root_turn_id`, and CodeBuddy / Antigravity by consecutive same-prompt requests in a session. "
        "**Sum** calls within a turn into one row, including each call's cache reads. "
        "Codex, Cursor and Antigravity Credit is `—`; no cost estimate is made.\n"
        "> Snapshot: only persisted, collected usage at report generation; later requests are excluded.\n"
        "{end}\n"
    ).format(start=START, rows="".join(rows), end=END, detail_note=detail_note,
             health=render_health(requests, collection or {}, warning))


def render_health(requests: list[dict], collection: dict, warning: str) -> str:
    lines = []
    mode = collection.get("mode")
    codex = [r for r in requests if r.get("client") == CLIENT_CODEX]
    if codex:
        main = [r for r in codex if r.get("agent_kind") != "subagent" and r.get("agent_type") != "guardian"]
        sub = [r for r in codex if r.get("agent_kind") == "subagent" and r.get("agent_type") != "guardian"]
        guardian = [r for r in codex if r.get("agent_type") == "guardian"]
        def count(rows):
            return sum(as_int((r.get("usage") or {}).get("total_tokens")) for r in rows)
        approvals = f"guardian approvals {len(guardian)} model requests / {count(guardian):,} tokens; " if guardian else ""
        lines.append(f"> Observed Codex usage: main session {len(main)} model requests / {count(main):,} tokens; "
                     f"subagents {len(sub)} model requests / {count(sub):,} tokens; {approvals}total {len(codex)} model requests / {count(codex):,} tokens.")
    status_labels = {"ok": "collected snapshot", "partial": "partial data", "missing": "missing log",
                     "unsupported": "legacy cumulative logs unsupported", "pending": "waiting for persisted usage"}
    sessions = (collection.get("codex") or {}).get("sessions", {})
    for session, health in sessions.items():
        label = status_labels.get(health.get("status"), "unknown collection status")
        sources = ", ".join(f'{x.get("thread_id", "?")}: {status_labels.get(x.get("status"), "unknown")}'
                           for x in health.get("sources", []))
        lines.append(f"> Codex collection status: {label} (root session {session}, as of {health.get('as_of', 'unknown')}).")
        if sources:
            lines.append("> Thread status: " + sources + ".")
        discovery = health.get("guardian_discovery", {})
        if discovery.get("status") != "ok":
            lines.append("> Guardian discovery is incomplete or unverified; the snapshot may omit internal approval usage.")
    if not sessions and mode != "offline":
        lines.append("> Codex collection status: not registered; usage cannot be assumed complete or zero.")
    if warning:
        lines.append("> Collection note: " + warning)
    if not requests:
        lines.append("> No usage records collected; this does not mean complete zero usage.")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Zero-Hook Offline Scanners (CodeBuddy IDE/CLI, Codex, Claude Code)
# ---------------------------------------------------------------------------

_CB_IDE_DATA_ROOTS = (
    "Library/Application Support/CodeBuddyExtension/Data",
    ".config/CodeBuddyExtension/Data",
    "AppData/Roaming/CodeBuddyExtension/Data",
)
_CLAIM_LEDGER_ENV = "WALLY_TOKEN_CLAIMS"
_DEFAULT_CLAIM_LEDGER = Path.home() / ".wally" / "wally-init" / "token_claims.json"
_MAX_CLAIMS = 5000


def _parse_iso_ms(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val if val > 10**12 else val * 1000
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return int(datetime.fromisoformat(text).timestamp() * 1000)
        except ValueError:
            try:
                return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
            except ValueError:
                return 0
    return 0


def _normalize_offline_usage(raw: dict) -> dict:
    if not isinstance(raw, dict):
        return {
            "input_tokens": 0, "uncached_input_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "output_tokens": 0, "reasoning_output_tokens": 0,
            "total_tokens": 0, "credit": 0.0,
        }
    cache_read = as_int(
        raw.get("cache_read_tokens")
        or raw.get("cached_input_tokens")
        or raw.get("cache_read_input_tokens")
        or raw.get("cacheTokens")
    )
    cache_write = as_int(
        raw.get("cache_write_tokens")
        or raw.get("cache_write_input_tokens")
        or raw.get("cache_creation_input_tokens")
        or raw.get("cachedWriteTokens")
    )
    out = as_int(raw.get("output_tokens") or raw.get("outputTokens"))
    reasoning = as_int(raw.get("reasoning_output_tokens") or raw.get("reasoningTokens"))
    if "uncached_input_tokens" in raw and "input_tokens" not in raw:
        uncached = as_int(raw.get("uncached_input_tokens"))
        inp = uncached + cache_read + cache_write
    else:
        inp = as_int(raw.get("input_tokens") or raw.get("inputTokens"))
        uncached = as_int(raw.get("cachedMissTokens")) or max(0, inp - cache_read - cache_write)
    total = as_int(raw.get("total_tokens") or raw.get("totalTokens")) or (inp + out)
    credit = as_float(raw.get("credit"))
    return {
        "input_tokens": inp,
        "uncached_input_tokens": uncached,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
        "total_tokens": total,
        "credit": credit,
    }


def parse_task_window_ms(overview: Path, since_arg: str = "", until_arg: str = "") -> tuple[int, int]:
    now_ms = int(time.time() * 1000)
    end_ms = _parse_iso_ms(until_arg) if until_arg else now_ms
    if since_arg:
        start_ms = _parse_iso_ms(since_arg)
        if start_ms > 0:
            return start_ms, end_ms
    try:
        text = overview.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return max(0, end_ms - 24 * 3600 * 1000), end_ms
    # Strip previously rendered token block so its own window timestamp never drifts backwards.
    text = re.sub(re.escape(START) + r".*?" + re.escape(END), "", text, flags=re.DOTALL)
    stamps = [
        _parse_iso_ms(m.group(0))
        for m in re.finditer(r"\b\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\b", text)
    ]
    stamps = [s for s in stamps if s > 0]
    if stamps:
        # 60s grace before first logged timestamp to capture the initial Clarify prompt.
        return max(0, min(stamps) - 60_000), end_ms
    date_m = re.search(r"\|\s*(?:\u521b\u5efa\u65e5\u671f|Created)\s*\|\s*(\d{4}-\d{2}-\d{2})\s*\|", text)
    if date_m:
        day_ms = _parse_iso_ms(date_m.group(1) + " 00:00:00")
        if day_ms > 0:
            return day_ms, end_ms
    return max(0, end_ms - 24 * 3600 * 1000), end_ms


def _clean_prompt_text(text: str) -> str:
    if not text:
        return ""
    m = re.search(r"<user_query>\s*(.*?)\s*</user_query>", text, re.DOTALL)
    if m:
        return m.group(1).strip()
    cleaned = re.sub(r"<system-reminder\b.*?</system-reminder>", "", text, flags=re.DOTALL).strip()
    return cleaned or text.strip()


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") in ("text", "input_text") and item.get("text"):
                parts.append(str(item["text"]))
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        return "\n".join(parts).strip()
    return ""


def _repo_path_variants(repo: Path) -> set[str]:
    variants = {str(repo), str(repo.resolve())}
    for v in list(variants):
        if v.startswith("/private/tmp/"):
            variants.add(v[len("/private"):])
        elif v.startswith("/tmp/"):
            variants.add("/private" + v)
    return {v.rstrip("/") for v in variants if v}


def scan_codebuddy_offline(repo: Path, branch: str, start_ms: int, end_ms: int) -> list[dict]:
    records: list[dict] = []
    variants = _repo_path_variants(repo)
    hashes = {hashlib.md5(v.encode("utf-8")).hexdigest() for v in variants}

    # 1. CodeBuddy IDE: history/<md5(repo_path)>/<session_id>/index.json
    home = Path.home()
    roots = [home / rel for rel in _CB_IDE_DATA_ROOTS]
    env_dir = os.environ.get("CODEBUDDY_EXTENSION_DATA")
    if env_dir:
        roots.append(Path(env_dir))
    for root in roots:
        if not root.is_dir():
            continue
        for ws_hash in hashes:
            for idx_path in root.glob(f"*/CodeBuddyIDE/*/history/{ws_hash}/*/index.json"):
                try:
                    if idx_path.stat().st_mtime * 1000 < start_ms - 3600_000:
                        continue
                    data = json.loads(idx_path.read_text(encoding="utf-8", errors="replace"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict) or not isinstance(data.get("requests"), list):
                    continue
                session_id = idx_path.parent.name
                meta_map = {
                    m["id"]: m for m in (data.get("messages") or [])
                    if isinstance(m, dict) and m.get("id")
                }
                msg_cache: dict[str, dict] = {}

                def _read_msg(mid: str, sdir: Path = idx_path.parent, msg_cache: dict[str, dict] = msg_cache) -> dict:
                    if mid not in msg_cache:
                        try:
                            val = json.loads((sdir / "messages" / f"{mid}.json").read_text(encoding="utf-8", errors="replace"))
                            msg_cache[mid] = val if isinstance(val, dict) else {}
                        except (OSError, ValueError):
                            msg_cache[mid] = {}
                    return msg_cache[mid]

                for req in data["requests"]:
                    if not isinstance(req, dict) or not req.get("id") or not isinstance(req.get("usage"), dict):
                        continue
                    ts = _parse_iso_ms(req.get("startedAt"))
                    if ts and (ts < start_ms or ts > end_ms):
                        continue
                    usage = _normalize_offline_usage(req["usage"])
                    if usage["total_tokens"] <= 0:
                        continue
                    refs = req.get("messages") or []
                    prompt, model = "", "unknown"
                    for mid in reversed(list(refs)):
                        role = meta_map.get(mid, {}).get("role")
                        if role == "user" and not prompt:
                            mobj = _read_msg(mid)
                            raw_body = mobj.get("message")
                            body = json.loads(raw_body) if isinstance(raw_body, str) else (raw_body if isinstance(raw_body, dict) else {})
                            prompt = _clean_prompt_text(_extract_content_text(body.get("content")))[:500]
                        elif role == "assistant" and model == "unknown":
                            mobj = _read_msg(mid)
                            try:
                                extra = json.loads(mobj.get("extra") or "{}")
                            except ValueError:
                                extra = {}
                            if isinstance(extra, dict):
                                model = str(extra.get("modelName") or extra.get("modelId") or "unknown")
                    records.append({
                        "request_id": str(req["id"]),
                        "session_id": session_id,
                        "branch": branch,
                        "client": CLIENT_CODEBUDDY,
                        "source": "ide_index",
                        "transcript_path": str(idx_path),
                        "started_at": ts,
                        "prompt": prompt,
                        "model": model,
                        "usage": usage,
                    })

    # 2. CodeBuddy CLI: ~/.codebuddy/projects/<dashed-repo-path>/*.jsonl
    cli_root = home / ".codebuddy" / "projects"
    if cli_root.is_dir():
        slugs = {v.lstrip("/").replace("/", "-") for v in variants}
        for slug in slugs:
            proj_dir = cli_root / slug
            if not proj_dir.is_dir():
                continue
            for jpath in proj_dir.glob("*.jsonl"):
                try:
                    if jpath.stat().st_mtime * 1000 < start_ms - 3600_000:
                        continue
                    msgs = []
                    for ln in jpath.read_text(encoding="utf-8", errors="replace").splitlines():
                        try:
                            obj = json.loads(ln)
                            if isinstance(obj, dict):
                                msgs.append(obj)
                        except ValueError:
                            continue
                except OSError:
                    continue
                by_id = {m["id"]: m for m in msgs if m.get("id")}
                for m in msgs:
                    if m.get("role") != "assistant" or not m.get("id"):
                        continue
                    ts = _parse_iso_ms(m.get("timestamp") or m.get("createdAt"))
                    if ts and (ts < start_ms or ts > end_ms):
                        continue
                    usage = {}
                    provider = m.get("providerData") if isinstance(m.get("providerData"), dict) else {}
                    raw_u = provider.get("rawUsage") if isinstance(provider.get("rawUsage"), dict) else {}
                    for container, key in ((provider, "usage"), (provider, "rawUsage"), (m.get("message"), "usage")):
                        if isinstance(container, dict) and isinstance(container.get(key), dict):
                            u = _normalize_offline_usage(container[key])
                            if u["total_tokens"] > 0:
                                if not u["credit"] and raw_u:
                                    u["credit"] = as_float(raw_u.get("credit"))
                                usage = u
                                break
                    if not usage:
                        continue
                    prompt = ""
                    seen: set[str] = set()
                    node = by_id.get(str(m.get("parentId") or ""))
                    while isinstance(node, dict) and str(node.get("id") or "") not in seen:
                        seen.add(str(node.get("id") or ""))
                        if node.get("role") == "user":
                            prompt = _clean_prompt_text(_extract_content_text(node.get("content")))[:500]
                            break
                        node = by_id.get(str(node.get("parentId") or ""))
                    records.append({
                        "request_id": str(m["id"]),
                        "session_id": jpath.stem,
                        "branch": branch,
                        "client": CLIENT_CODEBUDDY,
                        "source": "cli_jsonl",
                        "transcript_path": str(jpath),
                        "started_at": ts,
                        "prompt": prompt,
                        "model": str(m.get("model") or provider.get("model") or "unknown"),
                        "usage": usage,
                    })
    return records


def scan_codex_offline(repo: Path, branch: str, start_ms: int, end_ms: int) -> list[dict]:
    records: list[dict] = []
    variants = _repo_path_variants(repo)
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    if not codex_home.is_dir():
        return records
    for folder in (codex_home / "sessions", codex_home / "archived_sessions"):
        if not folder.is_dir():
            continue
        for jpath in folder.glob("**/*.jsonl"):
            try:
                if jpath.stat().st_mtime * 1000 < start_ms - 3600_000:
                    continue
                with jpath.open("r", encoding="utf-8", errors="replace") as fh:
                    first_line = fh.readline()
                    if not first_line:
                        continue
                    meta_row = json.loads(first_line)
                    if meta_row.get("type") != "session_meta" or not isinstance(meta_row.get("payload"), dict):
                        continue
                    meta = meta_row["payload"]
                    cwd = str(meta.get("cwd") or "").rstrip("/")
                    if not cwd:
                        continue
                    cwd_variants = _repo_path_variants(Path(cwd))
                    if not (cwd_variants & variants):
                        continue
                    lines = fh.read().splitlines()
            except (OSError, ValueError):
                continue

            source = meta.get("source")
            sub = source.get("subagent", {}) if isinstance(source, dict) else {}
            spawn = sub.get("thread_spawn", {}) if isinstance(sub, dict) else {}
            thread_id = str(meta.get("id") or "")
            session_id = str(meta.get("session_id") or thread_id)
            parent_tid = str(meta.get("parent_thread_id") or spawn.get("parent_thread_id") or "")
            agent_type = "guardian" if sub.get("other") == "guardian" else ""
            contexts: dict[str, dict] = {}
            cur_turn = ""
            for ln in lines:
                if not ln.strip():
                    continue
                try:
                    row = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
                    continue
                kind = row.get("type")
                payload = row["payload"]
                if kind == "turn_context":
                    cur_turn = str(payload.get("turn_id") or "")
                    ctx = contexts.setdefault(cur_turn, {})
                    ctx["model"] = str(payload.get("model") or "unknown")
                    ctx["root_turn_id"] = str(payload.get("root_turn_id") or cur_turn)
                elif kind == "event_msg" and payload.get("type") == "task_started":
                    cur_turn = str(payload.get("turn_id") or "")
                elif kind == "event_msg" and payload.get("type") == "item_completed":
                    item = payload.get("item") or {}
                    if item.get("type") == "UserMessage" and agent_type != "guardian":
                        t_id = str(payload.get("turn_id") or cur_turn)
                        contexts.setdefault(t_id, {})["prompt"] = _extract_content_text(item.get("content"))[:500]
                elif kind == "response_item" and agent_type != "guardian":
                    if payload.get("type") == "message" and payload.get("role") == "user":
                        contexts.setdefault(cur_turn, {})["prompt"] = _extract_content_text(payload.get("content"))[:500]
                elif kind == "token_usage_record":
                    if thread_id and payload.get("thread_id") and payload.get("thread_id") != thread_id:
                        continue
                    resp_id = str(payload.get("response_id") or "")
                    turn_id = str(payload.get("turn_id") or cur_turn)
                    root_turn = str(payload.get("root_turn_id") or turn_id)
                    if not resp_id:
                        continue
                    ts = _parse_iso_ms(row.get("timestamp"))
                    if ts and (ts < start_ms or ts > end_ms):
                        continue
                    usage = _normalize_offline_usage(payload.get("usage") or {})
                    if usage["total_tokens"] <= 0:
                        continue
                    ctx = contexts.get(turn_id, {})
                    records.append({
                        "request_id": "codex:" + resp_id,
                        "client": CLIENT_CODEX,
                        "source": "codex_rollout",
                        "session_id": session_id,
                        "branch": branch,
                        "thread_id": thread_id,
                        "turn_id": turn_id,
                        "root_turn_id": root_turn,
                        "parent_thread_id": parent_tid,
                        "agent_kind": "subagent" if parent_tid else "main",
                        **({"agent_type": "guardian"} if agent_type == "guardian" else {}),
                        "transcript_path": str(jpath),
                        "started_at": ts,
                        "prompt": ctx.get("prompt", ""),
                        "model": ctx.get("model", "unknown"),
                        "usage": usage,
                    })
    return records


def scan_claude_offline(repo: Path, branch: str, start_ms: int, end_ms: int) -> list[dict]:
    records: list[dict] = []
    variants = _repo_path_variants(repo)
    roots = [Path.home() / ".claude" / "projects"]
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if env_dir:
        roots.append(Path(env_dir) / "projects")
    slugs = set()
    for v in variants:
        slugs.add(v.replace("/", "-"))
        slugs.add(v.lstrip("/").replace("/", "-"))
    for root in roots:
        if not root.is_dir():
            continue
        for slug in slugs:
            proj_dir = root / slug
            if not proj_dir.is_dir():
                continue
            for jpath in proj_dir.glob("*.jsonl"):
                try:
                    if jpath.stat().st_mtime * 1000 < start_ms - 3600_000:
                        continue
                    lines = jpath.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                last_prompt = ""
                by_req: dict[str, dict] = {}
                for idx, ln in enumerate(lines):
                    if not ln.strip():
                        continue
                    try:
                        entry = json.loads(ln)
                    except ValueError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
                    role = str(msg.get("role") or entry.get("type") or "").strip()
                    if role == "user" and not entry.get("isMeta"):
                        txt = _extract_content_text(msg.get("content") if msg else entry.get("content"))
                        if txt:
                            last_prompt = txt[:500]
                        continue
                    raw_usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
                    if not raw_usage:
                        continue
                    entry_branch = str(entry.get("gitBranch") or "").strip()
                    if entry_branch and branch and entry_branch != branch:
                        continue
                    ts = _parse_iso_ms(entry.get("timestamp"))
                    if ts and (ts < start_ms or ts > end_ms):
                        continue
                    req_id = str(entry.get("requestId") or msg.get("id") or entry.get("uuid") or f"claude-{jpath.stem}-{idx}").strip()
                    usage = _normalize_offline_usage({
                        "uncached_input_tokens": raw_usage.get("input_tokens"),
                        "cache_read_input_tokens": raw_usage.get("cache_read_input_tokens"),
                        "cache_creation_input_tokens": raw_usage.get("cache_creation_input_tokens"),
                        "output_tokens": raw_usage.get("output_tokens"),
                    })
                    if usage["total_tokens"] <= 0:
                        continue
                    by_req[req_id] = {
                        "request_id": req_id,
                        "session_id": str(entry.get("sessionId") or jpath.stem),
                        "branch": branch,
                        "client": CLIENT_CLAUDE,
                        "source": "claude_offline",
                        "transcript_path": str(jpath),
                        "started_at": ts,
                        "prompt": last_prompt,
                        "model": str(msg.get("model") or "unknown"),
                        "usage": usage,
                    }
                records.extend(by_req.values())
    return records


def _antigravity_workspace_conversations(app_dir: Path, variants: set[str]) -> set[str]:
    """Resolve Antigravity conversation IDs strictly owned by the target workspace."""
    db_path = app_dir / "conversation_summaries.db"
    if not db_path.is_file():
        return set()
    conn = None
    try:
        try:
            conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0.3)
        except sqlite3.Error:
            conn = sqlite3.connect(db_path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0.3)
        rows = conn.execute(
            "SELECT conversation_id, workspace_uris, parent_conversation_id FROM conversation_summaries"
        ).fetchall()
    except (sqlite3.Error, OSError):
        return set()
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    matched: set[str] = set()
    parents: dict[str, str] = {}
    for conv_id, raw_uris, parent_id in rows:
        cid = str(conv_id or "").strip()
        if not cid:
            continue
        if parent_id:
            parents[cid] = str(parent_id).strip()
        if not raw_uris:
            continue
        try:
            uris = json.loads(raw_uris) if isinstance(raw_uris, str) else raw_uris
        except ValueError:
            continue
        if not isinstance(uris, list):
            continue
        for uri in uris:
            if not isinstance(uri, str):
                continue
            path_str = unquote(uri)
            if path_str.startswith("file://"):
                path_str = path_str[len("file://"):]
            if path_str and (_repo_path_variants(Path(path_str)) & variants):
                matched.add(cid)
                break

    # Include direct/nested subagent conversations belonging to a matched parent conversation.
    changed = True
    while changed:
        changed = False
        for cid, pid in parents.items():
            if pid in matched and cid not in matched:
                matched.add(cid)
                changed = True
    return matched


def scan_antigravity_offline(repo: Path, branch: str, start_ms: int, end_ms: int) -> list[dict]:
    """Scan Antigravity local transcripts strictly bound to the target workspace."""
    records: list[dict] = []
    variants = _repo_path_variants(repo)
    app_dirs: list[Path] = []
    for env_key in ("ANTIGRAVITY_APP_DATA_DIR", "GEMINI_ANTIGRAVITY_DIR"):
        env_val = os.environ.get(env_key)
        if env_val:
            app_dirs.append(Path(env_val).expanduser())
    app_dirs.append(Path.home() / ".gemini" / "antigravity")
    seen_dirs: set[str] = set()
    for app_dir in app_dirs:
        key = str(app_dir)
        brain_root = app_dir / "brain"
        if key in seen_dirs or not brain_root.is_dir():
            continue
        seen_dirs.add(key)
        owned_convs = _antigravity_workspace_conversations(app_dir, variants)
        if not owned_convs:
            continue
        for conv_id in sorted(owned_convs):
            tpath = brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
            if not tpath.is_file():
                continue
            try:
                if tpath.stat().st_mtime * 1000 < start_ms - 3600_000:
                    continue
                raw_text = tpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            last_prompt = ""
            for ln in raw_text.splitlines():
                if not ln.strip():
                    continue
                try:
                    entry = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(entry, dict):
                    continue
                etype = str(entry.get("type") or "")
                if etype == "USER_INPUT":
                    content = str(entry.get("content") or "")
                    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
                    prompt = m.group(1).strip() if m else content.strip()
                    if prompt:
                        last_prompt = prompt[:500]
                    continue
                if etype != "PLANNER_RESPONSE":
                    continue
                ts = _parse_iso_ms(entry.get("created_at"))
                if ts and (ts < start_ms or ts > end_ms):
                    continue
                usage = _normalize_offline_usage({
                    "uncached_input_tokens": entry.get("input_tokens"),
                    "cache_read_tokens": entry.get("cache_read_tokens"),
                    "cache_write_tokens": entry.get("cache_write_tokens"),
                    "output_tokens": entry.get("output_tokens"),
                })
                if usage["total_tokens"] <= 0:
                    continue
                step_idx = entry.get("step_index")
                req_id = f"antigravity:{conv_id}:{step_idx}"
                records.append({
                    "request_id": req_id,
                    "session_id": conv_id,
                    "branch": branch,
                    "client": CLIENT_ANTIGRAVITY,
                    "source": "antigravity_transcript",
                    "transcript_path": str(tpath),
                    "started_at": ts,
                    "prompt": last_prompt,
                    "model": str(entry.get("model") or "unknown"),
                    "usage": usage,
                })
    return records


_GLOBAL_WALLY_DIR = Path.home() / ".wally" / "wally-init"
_CURSOR_GLOBAL_HOOK_SCRIPT = _GLOBAL_WALLY_DIR / "cursor_token_hook.py"
_CURSOR_GLOBAL_USAGE_LOG = _GLOBAL_WALLY_DIR / "cursor_usage.jsonl"
_CURSOR_HOOK_MARKER = "cursor_token_hook.py"

_CURSOR_HOOK_SOURCE = '''#!/usr/bin/env python3
"""Global user-level Cursor / Grok Build token collector (zero repo pollution)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

sys.dont_write_bytecode = True

STAGE_DIR = Path("/tmp/wally_debug/cursor_prompts")
USAGE_LOG = Path.home() / ".wally" / "wally-init" / "cursor_usage.jsonl"


def _install_deadline(sec: float = 2.5) -> None:
    def _abort(_s, _f):
        os._exit(0)
    try:
        signal.signal(signal.SIGALRM, _abort)
        if hasattr(signal, "setitimer") and hasattr(signal, "ITIMER_REAL"):
            signal.setitimer(signal.ITIMER_REAL, sec)
        else:
            signal.alarm(max(1, int(sec)))
    except Exception:
        pass


def _read_stdin_json(timeout_sec: float = 0.8) -> dict:
    try:
        fd = sys.stdin.fileno()
    except Exception:
        try:
            v = json.loads(sys.stdin.read() or "{}")
            return v if isinstance(v, dict) else {}
        except Exception:
            return {}
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout_sec
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            r, _, _ = select.select([fd], [], [], rem)
        except Exception:
            break
        if not r:
            break
        try:
            data = os.read(fd, 65536)
        except OSError:
            break
        if not data:
            break
        chunks.append(data)
        try:
            parsed = json.loads(b"".join(chunks).decode("utf-8", "replace"))
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    try:
        parsed = json.loads(b"".join(chunks).decode("utf-8", "replace"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _find_wally_repo(payload: dict) -> Path | None:
    cands: list[Path] = []
    for k in ("CURSOR_PROJECT_DIR", "CLAUDE_PROJECT_DIR"):
        if os.environ.get(k):
            cands.append(Path(os.environ[k]))
    for r in payload.get("workspace_roots") or []:
        if isinstance(r, str) and r:
            cands.append(Path(r))
    if isinstance(payload.get("cwd"), str) and payload["cwd"]:
        cands.append(Path(payload["cwd"]))
    cands.append(Path(os.getcwd()))
    for start in cands:
        try:
            cur = start.resolve()
        except OSError:
            cur = start
        while True:
            if (cur / ".wally" / "scripts" / "token_report.py").is_file():
                return cur
            if cur.parent == cur:
                break
            cur = cur.parent
    return None


def _git_branch(repo: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "branch", "--show-current"],
            cwd=str(repo),
            stderr=subprocess.DEVNULL,
            timeout=0.8,
        ).decode("utf-8", "replace").strip()
    except Exception:
        return ""


def _stage_path(gen_id: str) -> Path:
    safe = "".join(c for c in gen_id if c.isalnum() or c in "-_")[:128]
    return STAGE_DIR / f"{safe}.json"


def _as_int(v) -> int:
    try:
        return int(v or 0)
    except Exception:
        return 0


def main() -> None:
    payload = _read_stdin_json()
    event = str(payload.get("hook_event_name") or "")
    if event not in ("beforeSubmitPrompt", "afterAgentResponse", "stop"):
        return
    gen_id = str(payload.get("generation_id") or "").strip()
    if not gen_id:
        return
    repo = _find_wally_repo(payload)
    if repo is None:
        return
    model = str(payload.get("model_id") or payload.get("model") or "unknown")
    now_ms = int(time.time() * 1000)
    if event == "beforeSubmitPrompt":
        try:
            STAGE_DIR.mkdir(parents=True, exist_ok=True)
            _stage_path(gen_id).write_text(
                json.dumps(
                    {
                        "prompt": str(payload.get("prompt") or "").strip()[:500],
                        "model": model,
                        "started_at": now_ms,
                        "conversation_id": str(payload.get("conversation_id") or ""),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass
        return

    inp = _as_int(payload.get("input_tokens"))
    out = _as_int(payload.get("output_tokens"))
    cr = _as_int(payload.get("cache_read_tokens"))
    cw = _as_int(payload.get("cache_write_tokens"))
    total = inp + out
    if total <= 0:
        return
    stage = {}
    try:
        stage = json.loads(_stage_path(gen_id).read_text(encoding="utf-8"))
        if not isinstance(stage, dict):
            stage = {}
    except Exception:
        stage = {}
    rec = {
        "request_id": gen_id,
        "session_id": str(payload.get("conversation_id") or stage.get("conversation_id") or ""),
        "repo_root": str(repo),
        "branch": _git_branch(repo),
        "client": "cursor",
        "source": "cursor_global_hook",
        "started_at": _as_int(stage.get("started_at")) or now_ms,
        "prompt": str(stage.get("prompt") or ""),
        "model": str(stage.get("model") or model),
        "usage": {
            "input_tokens": inp,
            "uncached_input_tokens": max(0, inp - cr - cw),
            "cache_read_tokens": cr,
            "cache_write_tokens": cw,
            "output_tokens": out,
            "reasoning_output_tokens": 0,
            "total_tokens": total,
            "credit": 0.0,
        },
    }
    try:
        USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with USAGE_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\\n")
    except OSError:
        pass


if __name__ == "__main__":
    _install_deadline()
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
'''


def ensure_global_cursor_hook() -> bool:
    """Idempotently register the user-level Cursor/Grok Build token hook in ~/.cursor/hooks.json."""
    cursor_dir = Path.home() / ".cursor"
    if not cursor_dir.is_dir():
        return False
    try:
        _GLOBAL_WALLY_DIR.mkdir(parents=True, exist_ok=True)
        existing_script = (
            _CURSOR_GLOBAL_HOOK_SCRIPT.read_text(encoding="utf-8")
            if _CURSOR_GLOBAL_HOOK_SCRIPT.is_file()
            else ""
        )
        if existing_script != _CURSOR_HOOK_SOURCE:
            tmp_s = _CURSOR_GLOBAL_HOOK_SCRIPT.with_suffix(".tmp")
            tmp_s.write_text(_CURSOR_HOOK_SOURCE, encoding="utf-8")
            tmp_s.replace(_CURSOR_GLOBAL_HOOK_SCRIPT)
    except OSError:
        return False

    cfg_path = cursor_dir / "hooks.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        if not isinstance(cfg, dict):
            return False
    except (OSError, ValueError):
        return False
    cfg.setdefault("version", 1)
    hooks = cfg.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return False
    cmd = f'python3 "{_CURSOR_GLOBAL_HOOK_SCRIPT}"'
    changed = False
    for event in ("beforeSubmitPrompt", "afterAgentResponse", "stop"):
        bucket = hooks.get(event)
        if bucket is None:
            bucket = []
            hooks[event] = bucket
        if not isinstance(bucket, list):
            continue
        already = any(
            isinstance(entry, dict) and _CURSOR_HOOK_MARKER in str(entry.get("command") or "")
            for entry in bucket
        )
        if not already:
            bucket.append({"type": "command", "command": cmd, "timeout": 3})
            changed = True
    if changed:
        try:
            tmp = cfg_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(cfg_path)
        except OSError:
            return False
    return changed


def uninstall_global_cursor_hook() -> bool:
    """Remove Wally's user-level Cursor hook entries from ~/.cursor/hooks.json."""
    cfg_path = Path.home() / ".cursor" / "hooks.json"
    if not cfg_path.is_file():
        return False
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict) or not isinstance(cfg.get("hooks"), dict):
            return False
    except (OSError, ValueError):
        return False
    changed = False
    for event in ("beforeSubmitPrompt", "afterAgentResponse", "stop"):
        bucket = cfg["hooks"].get(event)
        if not isinstance(bucket, list):
            continue
        kept = [
            e for e in bucket
            if not (isinstance(e, dict) and _CURSOR_HOOK_MARKER in str(e.get("command") or ""))
        ]
        if len(kept) != len(bucket):
            cfg["hooks"][event] = kept
            changed = True
    if changed:
        tmp = cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(cfg_path)
    return changed


def scan_cursor_global_offline(repo: Path, branch: str, start_ms: int, end_ms: int) -> list[dict]:
    """Read user-level ~/.wally/wally-init/cursor_usage.jsonl and max-merge by generation_id."""
    if not _CURSOR_GLOBAL_USAGE_LOG.is_file():
        return []
    variants = _repo_path_variants(repo)
    merged: dict[str, dict] = {}
    try:
        lines = _CURSOR_GLOBAL_USAGE_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for ln in lines:
        if not ln.strip():
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        repo_root = str(rec.get("repo_root") or "").rstrip("/")
        if not repo_root or not (_repo_path_variants(Path(repo_root)) & variants):
            continue
        ts = _parse_iso_ms(rec.get("started_at"))
        if ts and (ts < start_ms or ts > end_ms):
            continue
        rid = str(rec.get("request_id") or "").strip()
        usage = _normalize_offline_usage(rec.get("usage") or {})
        if not rid or usage["total_tokens"] <= 0:
            continue
        prev = merged.get(rid)
        if prev is None:
            merged[rid] = {
                "request_id": rid,
                "session_id": str(rec.get("session_id") or ""),
                "branch": str(rec.get("branch") or branch),
                "client": CLIENT_CURSOR,
                "source": "cursor_global_hook",
                "started_at": ts,
                "prompt": str(rec.get("prompt") or ""),
                "model": str(rec.get("model") or "unknown"),
                "usage": usage,
            }
        else:
            pu = prev["usage"]
            for k in ("input_tokens", "uncached_input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "total_tokens"):
                pu[k] = max(as_int(pu.get(k)), as_int(usage.get(k)))
            if not prev.get("prompt") and rec.get("prompt"):
                prev["prompt"] = str(rec["prompt"])
            if prev.get("model") == "unknown" and rec.get("model"):
                prev["model"] = str(rec["model"])
    return list(merged.values())


def _claim_ledger_path() -> Path:
    env = os.environ.get(_CLAIM_LEDGER_ENV)
    return Path(env).expanduser() if env else _DEFAULT_CLAIM_LEDGER


def _filter_and_claim(task_key: str, records: list[dict], *, dry_run: bool = False) -> list[dict]:
    ledger_path = _claim_ledger_path()
    try:
        claims = json.loads(ledger_path.read_text(encoding="utf-8"))
        if not isinstance(claims, dict):
            claims = {}
    except (OSError, ValueError):
        claims = {}
    kept: list[dict] = []
    dirty = False
    for rec in records:
        rid = str(rec.get("request_id") or "")
        if not rid:
            continue
        owner = claims.get(rid)
        if owner and owner != task_key:
            continue
        kept.append(rec)
        if owner != task_key:
            claims[rid] = task_key
            dirty = True
    if dirty and not dry_run:
        if len(claims) > _MAX_CLAIMS:
            keys = list(claims.keys())[-_MAX_CLAIMS:]
            claims = {k: claims[k] for k in keys}
        try:
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = ledger_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(claims, ensure_ascii=False), encoding="utf-8")
            tmp.replace(ledger_path)
        except OSError:
            pass
    return kept


def collect_offline_requests(
    repo: Path,
    branch: str,
    overview: Path,
    *,
    since_arg: str = "",
    until_arg: str = "",
    dry_run: bool = False,
) -> tuple[list[dict], dict]:
    start_ms, end_ms = parse_task_window_ms(overview, since_arg, until_arg)
    by_id: dict[str, dict] = {}
    # Merge legacy token.json if present (backward compatibility)
    legacy_file = overview.parent / TOKEN_FILE_NAME
    if legacy_file.is_file():
        for rec in load_requests(legacy_file):
            rid = str(rec.get("request_id") or "")
            if rid:
                by_id[rid] = rec
    for rec in scan_codebuddy_offline(repo, branch, start_ms, end_ms):
        by_id[rec["request_id"]] = rec
    for rec in scan_codex_offline(repo, branch, start_ms, end_ms):
        by_id[rec["request_id"]] = rec
    for rec in scan_claude_offline(repo, branch, start_ms, end_ms):
        by_id[rec["request_id"]] = rec
    for rec in scan_antigravity_offline(repo, branch, start_ms, end_ms):
        by_id[rec["request_id"]] = rec
    for rec in scan_cursor_global_offline(repo, branch, start_ms, end_ms):
        by_id[rec["request_id"]] = rec

    task_key = f"{repo.resolve()}::{overview.parent.name}"
    records = _filter_and_claim(task_key, list(by_id.values()), dry_run=dry_run)
    records.sort(key=lambda item: (as_int(item.get("started_at")), item.get("request_id", "")))
    win_start = datetime.fromtimestamp(start_ms / 1000).strftime("%Y-%m-%d %H:%M:%S") if start_ms else "—"
    win_end = datetime.fromtimestamp(end_ms / 1000).strftime("%Y-%m-%d %H:%M:%S") if end_ms else "—"
    collection = {
        "mode": "offline",
        "scanned_clients": ["CodeBuddy", "Codex", "Claude Code", "Antigravity"],
        "window_label": f"{win_start} ~ {win_end}",
    }
    return records, collection


def patch_overview(path: Path, block: str) -> None:
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(
        re.escape(START) + r".*?" + re.escape(END)
        + r"\n?(?:\n?> (?:\u53e3\u5f84|\u7c92\u5ea6)\uff1a[^\n]*\n?)*",
        re.DOTALL,
    )
    if not pattern.search(text):
        raise RuntimeError(f"{path} missing Token marker")
    updated, count = pattern.subn(lambda _: block.rstrip("\n") + "\n", text, count=1)
    if count != 1:
        raise RuntimeError(f"{path} Token marker is not unique")
    path.write_text(updated, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo", nargs="?", default=None)
    parser.add_argument("--branch")
    parser.add_argument("--overview")
    parser.add_argument("--since", default="", help="Override window start (YYYY-MM-DD HH:MM:SS)")
    parser.add_argument("--until", default="", help="Override window end (YYYY-MM-DD HH:MM:SS)")
    parser.add_argument("--dry-run", action="store_true", help="Scan and print report without editing 00-overview.md")
    parser.add_argument("--quiet", action="store_true", help="Suppress stdout summary (used by checkpoint auto-refresh)")
    parser.add_argument("--force", action="store_true", help="Allow scanning on main/master/release branches")
    parser.add_argument("--uninstall-cursor-hook", action="store_true", help="Remove Wally user-level Cursor hook from ~/.cursor/hooks.json")
    parser.add_argument("--no-refresh", action="store_true", help="Use only the saved usage store")
    args = parser.parse_args()

    if args.uninstall_cursor_hook:
        removed = uninstall_global_cursor_hook()
        print("[OK] Removed Wally hook from ~/.cursor/hooks.json" if removed else "[OK] No Wally hook found")
        return 0

    if not args.dry_run and not args.no_refresh:
        ensure_global_cursor_hook()

    start = Path(
        args.repo
        or os.environ.get("CODEBUDDY_PROJECT_DIR")
        or os.environ.get("CLAUDE_PROJECT_DIR")
        or os.environ.get("CURSOR_PROJECT_DIR")
        or os.getcwd()
    )
    repo = find_repo(start)
    if repo is None:
        print("[ERROR] Cannot find the .wally directory", file=sys.stderr)
        return 1
    branch = args.branch or git_branch(repo)
    if token_work_disabled(branch) and not (args.force or args.no_refresh):
        print(f"[SKIP] Token rollup is disabled for branch {branch!r}", file=sys.stderr)
        return 0
    overview = Path(args.overview) if args.overview else find_overview(repo, branch)
    if overview is None:
        print(f"[ERROR] Cannot find 00-overview.md for branch {branch!r}", file=sys.stderr)
        return 1

    warning = ""
    if args.no_refresh:
        token_file = overview.parent / TOKEN_FILE_NAME
        collection = {}
        requests = []
        try:
            store = json.loads(token_file.read_text(encoding="utf-8"))
            if not isinstance(store, dict) or not isinstance(store.get("requests"), list):
                raise ValueError("invalid token store")
            requests = sorted(
                (item for item in store["requests"] if isinstance(item, dict)),
                key=lambda item: (as_int(item.get("started_at")), str(item.get("request_id") or "")),
            )
            metadata = store.get("collection") or {}
            if isinstance(metadata, dict):
                collection = metadata
            else:
                warning = "Usage collection status is unreadable."
        except (OSError, ValueError):
            warning = "Usage ledger missing or unreadable; do not assume zero usage."
    else:
        requests, collection = collect_offline_requests(
            repo,
            branch,
            overview,
            since_arg=args.since,
            until_arg=args.until,
            dry_run=args.dry_run,
        )
    rendered = render(requests, TOKEN_FILE_NAME, collection, warning)
    if args.dry_run:
        print(rendered)
    else:
        patch_overview(overview, rendered)
    total = sum(
        as_int((item.get("usage") or {}).get("total_tokens")) for item in requests
    )
    credit = sum(
        as_float((item.get("usage") or {}).get("credit")) for item in requests
    )
    by_client: dict[str, int] = {}
    for item in requests:
        c = str(item.get("client") or "unknown")
        by_client[c] = by_client.get(c, 0) + 1
    client_summary = ", ".join(f"{k}={v}" for k, v in sorted(by_client.items())) or "none"
    if not args.quiet:
        print(
            f"[OK] Offline token rollup (0 hooks): {len(rollup_turns(requests))} conversation turns, "
            f"model requests {len(requests)}({client_summary}), observed {total:,} tokens, "
            f"{format_credit(credit)} credit → {overview}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
