import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from app.config import Settings, get_settings, is_rotator_alive
from app.utils.sse import format_openai_chunk, format_openai_done

logger = logging.getLogger("antigravity.bridge")


class AgyBridge:
    """
    Bridge core managing subprocess interactions with the Antigravity CLI (agy).
    Handles process isolation, NDJSON parsing, SSE streaming, rotator injection, and session titling.
    Cross-platform compatible with Windows, macOS, and Linux.
    """

    EFFORT_SUFFIX_RE = re.compile(r"-(xhigh|high|medium|low|max)$")
    ORCHESTRATOR_MODEL_RE = re.compile(r"(?:^|-)orchestrator(?:$|-|\s|\()", re.IGNORECASE)
    ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

    FALLBACK_MODELS: List[Dict[str, str]] = [
        {"id": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
        {"id": "gemini-4-neon-xhigh", "name": "Gemini 4 Neon (XHigh)"},
        {"id": "gemini-4-neon-medium", "name": "Gemini 4 Neon (Medium)"},
        {"id": "gemini-4-neon-low", "name": "Gemini 4 Neon (Low)"},
        {"id": "gemini-4-hydrogen-high", "name": "Gemini 4 Hydrogen (High)"},
        {"id": "gemini-4-hydrogen-xhigh", "name": "Gemini 4 Hydrogen (XHigh)"},
        {"id": "gemini-4-hydrogen-medium", "name": "Gemini 4 Hydrogen (Medium)"},
        {"id": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
        {"id": "gemini-4-argon-high", "name": "Gemini 4 Argon (High)"},
        {"id": "gemini-4-argon-medium", "name": "Gemini 4 Argon (Medium)"},
        {"id": "gemini-4-argon-low", "name": "Gemini 4 Argon (Low)"},
        {"id": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"},
        {"id": "gemini-pro-orchestrator-g1-pro", "name": "Orchestrator (Argon)"},
        {"id": "gemini-3.8-flash-high", "name": "Gemini 3.8 Flash (High)"},
        {"id": "gemini-3.8-flash-medium", "name": "Gemini 3.8 Flash (Medium)"},
        {"id": "gemini-3.8-flash-low", "name": "Gemini 3.8 Flash (Low)"},
        {"id": "claude-opus-5-5-high", "name": "Claude Opus 5.5 (High)"},
        {"id": "claude-opus-5-5-medium", "name": "Claude Opus 5.5 (Medium)"},
        {"id": "claude-opus-5-5-low", "name": "Claude Opus 5.5 (Low)"},
        {"id": "claude-sonnet-5-5-high", "name": "Claude Sonnet 5.5 (High)"},
        {"id": "claude-sonnet-5-5-medium", "name": "Claude Sonnet 5.5 (Medium)"},
        {"id": "claude-sonnet-5-5-low", "name": "Claude Sonnet 5.5 (Low)"},
        {"id": "gpt-oss-120b-medium", "name": "GPT-OSS 120B (Medium)"},
    ]

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self._cached_models: Optional[List[Dict[str, Any]]] = None
        self._api_conversation_ids: set = set()

    def _resolve_agy_binary(self) -> str:
        """
        Resolve the executable path for the agy binary across OSes (Windows, macOS, Linux).
        Resolves .cmd, .exe, .bat on Windows via shutil.which and common fallback locations.
        """
        agy = self.settings.agy_path
        # Search PATH for executable (resolves .exe/.cmd/.bat on Windows)
        found = shutil.which(agy)
        if found:
            return found

        # Fallback locations if not present in PATH
        if sys.platform == "win32":
            win_candidates = [
                Path.home() / "AppData" / "Local" / "Programs" / "Antigravity" / "agy.exe",
                Path.home() / ".local" / "bin" / "agy.exe",
                Path.home() / ".local" / "bin" / "agy.cmd",
                Path.home() / ".local" / "bin" / "agy.bat",
                Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "agy" / "agy.exe",
            ]
            for candidate in win_candidates:
                if candidate.is_file():
                    return str(candidate)
        else:
            unix_candidates = [
                Path.home() / ".local" / "bin" / "agy",
                Path("/usr/local/bin/agy"),
                Path("/opt/homebrew/bin/agy"),
            ]
            for candidate in unix_candidates:
                if candidate.is_file():
                    return str(candidate)

        return agy

    def _get_gemini_dirs(self) -> List[str]:
        """
        Cross-platform discovery of Antigravity CLI directory roots on Windows, macOS, and Linux.
        """
        home = Path.home()
        candidates = [
            home / ".gemini" / "antigravity-cli",
            home / ".gemini" / "antigravity",
            home / ".gemini" / "antigravity-ide",
            home / ".gemini" / "antigravity-acp",
        ]
        if sys.platform == "win32":
            local_appdata = os.getenv("LOCALAPPDATA")
            if local_appdata:
                candidates.append(Path(local_appdata) / "antigravity-cli")
                candidates.append(Path(local_appdata) / "antigravity")
                candidates.append(Path(local_appdata) / "antigravity-ide")
                candidates.append(Path(local_appdata) / "antigravity-acp")
            appdata = os.getenv("APPDATA")
            if appdata:
                candidates.append(Path(appdata) / "antigravity-cli")
                candidates.append(Path(appdata) / "antigravity")
                candidates.append(Path(appdata) / "antigravity-ide")
                candidates.append(Path(appdata) / "antigravity-acp")
        existing = [str(d) for d in candidates if d.is_dir()]
        return existing or [str(c) for c in candidates[:2]]

    async def _prepare_env(self, rotator_pool: Optional[str] = None) -> Dict[str, str]:
        """
        Prepare environment variables for the agy process.
        Injects CLOUD_CODE_URL if antigravity-rotator is responsive.
        When rotator_pool is specified (e.g. 'api'), appends /pool/<rotator_pool>
        so antigravity-rotator routes the CLI session to that account pool.
        """
        env = os.environ.copy()
        rotator_url = self.settings.rotator_url

        if rotator_url:
            alive = await is_rotator_alive(rotator_url)
            if alive:
                target_url = rotator_url.rstrip("/")
                if rotator_pool and "/pool/" not in target_url and "/account/" not in target_url:
                    target_url = f"{target_url}/pool/{rotator_pool.strip('/')}"
                env["CLOUD_CODE_URL"] = target_url
                logger.info("[Bridge] Antigravity Rotator is alive at %s. Injected CLOUD_CODE_URL.", target_url)
            else:
                logger.debug("[Bridge] Rotator at %s not responding; running with default environment.", rotator_url)
        return env

    def _format_prompt(self, prompt: str, conversation_id: Optional[str]) -> str:
        """
        Inject [API] prefix into the first turn of a new conversation to guarantee
        that Antigravity auto-titles the session with [API] in IDE and CLI history.
        """
        prefix = self.settings.api_session_prefix
        if not conversation_id and prefix:
            prefix_clean = prefix.strip()
            if prefix_clean and not prompt.startswith(prefix_clean):
                formatted = f"{prefix_clean} {prompt}"
                logger.debug("[Bridge] Injected session prefix into new conversation prompt.")
                return formatted
        return prompt

    async def _ensure_api_title(self, conversation_id: str) -> None:
        """
        Guarantee that the session title in Antigravity CLI/IDE history begins with [API].
        Retries over several intervals to catch titles written asynchronously by agy.
        """
        if not conversation_id:
            return
        prefix = self.settings.api_session_prefix
        if not prefix:
            return
        prefix_clean = prefix.strip() + " "

        gemini_dirs = self._get_gemini_dirs()

        # Retry delays: immediately, 0.5s, 1.2s, 2.5s
        delays = [0.0, 0.5, 1.2, 2.5]
        for delay in delays:
            if delay > 0:
                await asyncio.sleep(delay)

            updated = False
            for base_dir in gemini_dirs:
                if not os.path.isdir(base_dir):
                    continue

                # SQLite database
                db_path = os.path.join(base_dir, "conversation_summaries.db")
                if os.path.exists(db_path):
                    try:
                        conn = sqlite3.connect(db_path, timeout=5.0)
                        c = conn.cursor()
                        c.execute("SELECT title FROM conversation_summaries WHERE conversation_id = ?", (conversation_id,))
                        row = c.fetchone()
                        if row:
                            title = (row[0] or "").strip()
                            if not title:
                                new_title = f"{prefix_clean}API Session"
                            elif not title.startswith(prefix.strip()):
                                new_title = f"{prefix_clean}{title}".strip()
                            else:
                                new_title = None

                            if new_title:
                                c.execute(
                                    "UPDATE conversation_summaries SET title = ? WHERE conversation_id = ?",
                                    (new_title, conversation_id),
                                )
                                conn.commit()
                                updated = True
                                logger.info("[Bridge] Patched session title in DB (%s): '%s'", conversation_id, new_title)
                        conn.close()
                    except Exception as exc:
                        logger.debug("[Bridge] Error updating DB %s: %s", db_path, exc)

                # Annotation protobuf text
                pbtxt_path = os.path.join(base_dir, "annotations", f"{conversation_id}.pbtxt")
                if os.path.exists(pbtxt_path):
                    try:
                        with open(pbtxt_path, "r", encoding="utf-8") as f:
                            content = f.read()
                        def _repl(m):
                            t = m.group(1).strip()
                            if not t.startswith(prefix.strip()):
                                return f'title:"{prefix_clean}{t}"'
                            return m.group(0)
                        new_content = re.sub(r'title:\s*"([^"]+)"', _repl, content)
                        if new_content != content:
                            with open(pbtxt_path, "w", encoding="utf-8") as f:
                                f.write(new_content)
                            updated = True
                            logger.info("[Bridge] Patched annotation pbtxt for %s", conversation_id)
                    except Exception as exc:
                        logger.debug("[Bridge] Error updating pbtxt %s: %s", pbtxt_path, exc)

                # Cache metadata JSON
                cache_path = os.path.join(base_dir, "cache", "conversation_metadata.json")
                if os.path.exists(cache_path):
                    try:
                        with open(cache_path, "r", encoding="utf-8") as f:
                            cache_data = json.load(f)
                        if conversation_id in cache_data and "summary" in cache_data[conversation_id]:
                            t = (cache_data[conversation_id]["summary"].get("Title") or "").strip()
                            if not t:
                                cache_data[conversation_id]["summary"]["Title"] = f"{prefix_clean}API Session"
                                updated = True
                            elif not t.startswith(prefix.strip()):
                                cache_data[conversation_id]["summary"]["Title"] = f"{prefix_clean}{t}"
                                updated = True
                            if updated:
                                with open(cache_path, "w", encoding="utf-8") as f:
                                    json.dump(cache_data, f, indent=2)
                                logger.info("[Bridge] Patched cache metadata for %s", conversation_id)
                    except Exception as exc:
                        logger.debug("[Bridge] Error updating cache %s: %s", cache_path, exc)

            if updated:
                break

    async def patch_all_api_conversations(self) -> int:
        """
        Scan all conversation summaries and ensure any session originating from API
        has the [API] prefix attached to its title in SQLite, annotations, and cache.
        """
        prefix = self.settings.api_session_prefix
        if not prefix:
            return 0
        prefix_clean = prefix.strip() + " "
        gemini_dirs = self._get_gemini_dirs()

        total_patched = 0
        for base_dir in gemini_dirs:
            if not os.path.isdir(base_dir):
                continue

            db_path = os.path.join(base_dir, "conversation_summaries.db")
            if not os.path.exists(db_path):
                continue

            try:
                conn = sqlite3.connect(db_path, timeout=5.0)
                c = conn.cursor()
                c.execute(
                    "SELECT conversation_id, title, preview FROM conversation_summaries WHERE preview LIKE '[API]%' OR workspace_uris LIKE '%antigravity-api%'"
                )
                rows = c.fetchall()
                for cid, title, _ in rows:
                    t = (title or "").strip()
                    if not t.startswith(prefix.strip()):
                        clean_title = re.sub(r"^(api\s+|api\s*:\s*)", "", t, flags=re.IGNORECASE).strip()
                        new_title = f"{prefix_clean}{clean_title}".strip() if clean_title else f"{prefix_clean}API Session"
                        c.execute("UPDATE conversation_summaries SET title = ? WHERE conversation_id = ?", (new_title, cid))
                        total_patched += 1

                        pbtxt_path = os.path.join(base_dir, "annotations", f"{cid}.pbtxt")
                        if os.path.exists(pbtxt_path):
                            try:
                                with open(pbtxt_path, "r", encoding="utf-8") as f:
                                    cnt = f.read()
                                new_cnt = re.sub(r'title:\s*"([^"]+)"', f'title:"{new_title}"', cnt)
                                with open(pbtxt_path, "w", encoding="utf-8") as f:
                                    f.write(new_cnt)
                            except Exception:
                                pass
                conn.commit()
                conn.close()
            except Exception as exc:
                logger.debug("[Bridge] Error patching API conversations in %s: %s", db_path, exc)

        if total_patched > 0:
            logger.info("[Bridge] Verified and patched %d API session titles with prefix %s", total_patched, prefix_clean)
        return total_patched

    async def cleanup_conversations(
        self,
        conversation_id: Optional[str] = None,
        only_api: bool = True,
        older_than_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Garbage Collector: Safely delete temporary conversations and free disk/database storage.
        By default (only_api=True), strictly targets sessions with [API] prefix,
        sessions tracked by API bridge, or workspace in antigravity-api, safeguarding personal user conversations.
        """
        import glob
        import shutil

        gemini_dirs = self._get_gemini_dirs()

        targets_dict: Dict[str, Dict[str, str]] = {}

        # Scan ALL discovered gemini storage roots for matching conversations
        for base_dir in gemini_dirs:
            db_path = os.path.join(base_dir, "conversation_summaries.db")
            if not os.path.exists(db_path):
                continue
            try:
                conn = sqlite3.connect(db_path, timeout=5.0)
                c = conn.cursor()
                if conversation_id:
                    c.execute(
                        "SELECT conversation_id, title, preview, workspace_uris FROM conversation_summaries WHERE conversation_id = ?",
                        (conversation_id,),
                    )
                else:
                    c.execute(
                        "SELECT conversation_id, title, preview, workspace_uris FROM conversation_summaries WHERE title LIKE '[API]%' OR preview LIKE '[API]%' OR workspace_uris LIKE '%antigravity-api%'"
                    )
                rows = c.fetchall()
                for cid, title, preview, uris in rows:
                    is_api = (
                        (title and title.startswith("[API]"))
                        or (preview and preview.startswith("[API]"))
                        or (uris and "antigravity-api" in uris)
                        or (cid in self._api_conversation_ids)
                    )
                    if only_api and not is_api:
                        logger.warning("[Bridge] Skipping non-API conversation %s during cleanup for safety", cid)
                        continue
                    if cid not in targets_dict:
                        targets_dict[cid] = {"id": cid, "title": title or cid}
                conn.close()
            except Exception as exc:
                logger.error("[Bridge] Error querying conversation_summaries in %s: %s", db_path, exc)

        # Allow target deletion if explicit conversation_id was not yet in summaries table
        if conversation_id and not targets_dict:
            if not only_api or conversation_id in self._api_conversation_ids:
                targets_dict[conversation_id] = {"id": conversation_id, "title": conversation_id}

        targets_to_delete = list(targets_dict.values())
        deleted_records: List[Dict[str, str]] = []

        # Perform deletion across all discovered storage roots
        for item in targets_to_delete:
            cid = item["id"]
            for base_dir in gemini_dirs:
                if not os.path.isdir(base_dir):
                    continue

                # Remove from SQLite conversation_summaries and conversations_fts
                db_path = os.path.join(base_dir, "conversation_summaries.db")
                if os.path.exists(db_path):
                    try:
                        conn = sqlite3.connect(db_path, timeout=5.0)
                        c = conn.cursor()
                        c.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (cid,))
                        # Remove from virtual full-text search table if present
                        c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='conversations_fts'")
                        if c.fetchone():
                            try:
                                c.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (cid,))
                            except Exception:
                                pass
                        conn.commit()
                        conn.close()
                    except Exception as exc:
                        logger.debug("[Bridge] Error deleting %s from %s: %s", cid, db_path, exc)

                # Remove session files (conversations, annotations, presence locks, brain)
                for file_path in glob.glob(f"{base_dir}/**/{cid}*", recursive=True):
                    try:
                        if os.path.isdir(file_path):
                            shutil.rmtree(file_path, ignore_errors=True)
                        else:
                            os.remove(file_path)
                    except Exception as exc:
                        logger.debug("[Bridge] Error removing file %s: %s", file_path, exc)

                # Remove from cache metadata JSON
                cache_path = os.path.join(base_dir, "cache", "conversation_metadata.json")
                if os.path.exists(cache_path):
                    try:
                        with open(cache_path, "r", encoding="utf-8") as f:
                            c_data = json.load(f)
                        if cid in c_data:
                            del c_data[cid]
                            with open(cache_path, "w", encoding="utf-8") as f:
                                json.dump(c_data, f, indent=2)
                    except Exception as exc:
                        logger.debug("[Bridge] Error removing %s from cache json: %s", cid, exc)

                # Filter out deleted ID from history.jsonl
                hist_path = os.path.join(base_dir, "history.jsonl")
                if os.path.exists(hist_path):
                    try:
                        with open(hist_path, "r", encoding="utf-8") as f:
                            lines = f.readlines()
                        filtered_lines = [l for l in lines if cid not in l]
                        if len(filtered_lines) != len(lines):
                            with open(hist_path, "w", encoding="utf-8") as f:
                                f.writelines(filtered_lines)
                    except Exception as exc:
                        logger.debug("[Bridge] Error filtering history.jsonl: %s", exc)

            deleted_records.append(item)
            self._api_conversation_ids.discard(cid)
            logger.info("[Bridge] Cleaned up conversation %s ('%s')", cid, item["title"])

        # Crucial: Purge protobuf caches across all discovered roots so agy UI never displays ghost items
        for base_dir in gemini_dirs:
            if not os.path.isdir(base_dir):
                continue
            for pb_name in ("jetbox_summaries_proto.pb", "agyhub_summaries_proto.pb", "conversation_summaries_proto.pb"):
                pb_path = os.path.join(base_dir, pb_name)
                if os.path.exists(pb_path):
                    try:
                        os.remove(pb_path)
                    except Exception:
                        pass

        return {
            "status": "ok",
            "deleted_count": len(deleted_records),
            "deleted_conversations": deleted_records,
        }


    @classmethod
    def _is_orchestrator_model(cls, model_id: str) -> bool:
        return bool(cls.ORCHESTRATOR_MODEL_RE.search(model_id))

    def _resolve_model_and_effort(
        self,
        model: Optional[str],
        effort: Optional[str],
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Resolve model identifier and reasoning effort into a conflict-free pair for agy CLI.
        - Drops --effort for fixed-budget Orchestrator models (agy rejects --effort on them).
        - Rewrites suffixed model IDs (-low, -medium, -high, -xhigh, -max) when effort is specified:
          * Matching suffix drops the redundant --effort flag.
          * Known valid target variant (or unknown/custom model family) maps to `<base>-<effort>`.
          * Known model family without `<base>-<effort>` (e.g. gemini-4-argon + xhigh,
            gemini-4-neon + max, gpt-oss-120b + high) passes `<base>` + `--effort` so agy
            validates against live server capabilities and reports supported levels cleanly.
        """
        target_model = model or self.settings.default_model
        if not target_model or not effort:
            return target_model, effort

        if self._is_orchestrator_model(target_model):
            logger.warning(
                "[Bridge] Ignoring effort='%s' for fixed-budget Orchestrator model '%s'",
                effort,
                target_model,
            )
            return target_model, None

        match = self.EFFORT_SUFFIX_RE.search(target_model)
        if not match:
            return target_model, effort

        base_name = target_model[: match.start()]
        embedded_effort = match.group(1)
        if effort == embedded_effort:
            return target_model, None

        candidate = f"{base_name}-{effort}"
        known_ids = {
            m["id"]
            for m in (self._cached_models if self._cached_models is not None else self.FALLBACK_MODELS)
        }
        family_known = (
            target_model in known_ids
            or any(mid.startswith(f"{base_name}-") for mid in known_ids)
        )

        if family_known and candidate not in known_ids:
            return base_name, effort

        return candidate, None

    async def _auto_cleanup_conversation(self, conversation_id: str) -> None:
        """
        Automatically remove an ephemeral API conversation after agy finishes.
        Runs twice (immediately and after a brief delay) to catch asynchronous DB/cache writes.
        """
        if not conversation_id:
            return
        try:
            self._api_conversation_ids.add(conversation_id)
            await self.cleanup_conversations(conversation_id=conversation_id, only_api=True)
            await asyncio.sleep(1.5)
            self._api_conversation_ids.add(conversation_id)
            await self.cleanup_conversations(conversation_id=conversation_id, only_api=True)
        except Exception as exc:
            logger.debug("[Bridge] Auto-cleanup failed for %s: %s", conversation_id, exc)
        finally:
            self._api_conversation_ids.discard(conversation_id)

    def _build_command(
        self,
        prompt: str,
        conversation_id: Optional[str] = None,
        model: Optional[str] = None,
        mode: Optional[str] = None,
        effort: Optional[str] = None,
        dangerously_skip_permissions: Optional[bool] = None,
        add_dirs: Optional[List[str]] = None,
    ) -> List[str]:
        """
        Construct CLI argument list for agy non-interactive execution.
        """
        cmd = [self._resolve_agy_binary(), "--output-format", "stream-json"]

        if conversation_id:
            cmd.extend(["--conversation", conversation_id])

        if add_dirs:
            for extra_dir in add_dirs:
                if extra_dir:
                    cmd.extend(["--add-dir", extra_dir])

        target_model, effort = self._resolve_model_and_effort(model, effort)
        if target_model:
            cmd.extend(["--model", target_model])

        if mode:
            cmd.extend(["--mode", mode])

        if effort:
            cmd.extend(["--effort", effort])

        skip_perms = (
            dangerously_skip_permissions
            if dangerously_skip_permissions is not None
            else not self.settings.safe_mode
        )
        if skip_perms:
            cmd.append("--dangerously-skip-permissions")
        else:
            cmd.append("--sandbox")

        cmd.extend(["--print", prompt])
        return cmd

    async def stream_raw_events(
        self,
        prompt: str,
        conversation_id: Optional[str] = None,
        model: Optional[str] = None,
        mode: Optional[str] = None,
        effort: Optional[str] = None,
        cwd: Optional[str] = None,
        dangerously_skip_permissions: Optional[bool] = None,
        add_dirs: Optional[List[str]] = None,
        cleanup_dirs: Optional[List[str]] = None,
        auto_cleanup_conversation: Optional[bool] = None,
        rotator_pool: Optional[str] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        Asynchronously execute agy and yield parsed NDJSON event objects.
        Guarantees process cleanup on cancellation/client disconnect.
        """
        effective_prompt = self._format_prompt(prompt, conversation_id)
        captured_conv_id = conversation_id
        if conversation_id:
            self._api_conversation_ids.add(conversation_id)

        cmd = self._build_command(
            prompt=effective_prompt,
            conversation_id=conversation_id,
            model=model,
            mode=mode,
            effort=effort,
            dangerously_skip_permissions=dangerously_skip_permissions,
            add_dirs=add_dirs,
        )
        env = await self._prepare_env(rotator_pool=rotator_pool)
        work_dir = cwd or os.getcwd()

        logger.info("[Bridge] Launching agy process in %s: %s", work_dir, " ".join(cmd[:6]))

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=50 * 1024 * 1024,
            cwd=work_dir,
            env=env,
        )

        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break

                raw_line = line.decode("utf-8", errors="replace").strip()
                if not raw_line:
                    continue

                try:
                    event = json.loads(raw_line)
                    if event.get("event") == "init":
                        init_cid = event.get("conversation_id")
                        if init_cid:
                            captured_conv_id = init_cid
                            self._api_conversation_ids.add(init_cid)
                    yield event
                except json.JSONDecodeError:
                    logger.warning("[Bridge] Unparseable line from agy: %s", raw_line[:200])

            await proc.wait()
            if proc.returncode != 0:
                stderr_output = (await proc.stderr.read()).decode("utf-8", errors="replace")
                logger.error("[Bridge] agy exited with code %d. Stderr: %s", proc.returncode, stderr_output)
                yield {
                    "event": "error",
                    "error": {
                        "code": proc.returncode,
                        "message": stderr_output or f"agy exited with code {proc.returncode}",
                    },
                }

        except asyncio.CancelledError:
            logger.info("[Bridge] Client disconnected / stream cancelled. Terminating agy process...")
            raise
        finally:
            if proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=1.5)
                except (asyncio.TimeoutError, ProcessLookupError):
                    try:
                        if sys.platform == "win32":
                            try:
                                subprocess.run(
                                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                )
                            except Exception:
                                proc.kill()
                        else:
                            proc.kill()
                    except ProcessLookupError:
                        pass
                logger.debug("[Bridge] agy process terminated successfully.")

            if cleanup_dirs:
                for tmp_dir in cleanup_dirs:
                    if tmp_dir and os.path.isdir(tmp_dir):
                        shutil.rmtree(tmp_dir, ignore_errors=True)

            if captured_conv_id:
                use_auto_cleanup = (
                    auto_cleanup_conversation
                    if auto_cleanup_conversation is not None
                    else self.settings.auto_cleanup_api_conversations
                )
                if use_auto_cleanup and conversation_id is None:
                    asyncio.create_task(self._auto_cleanup_conversation(captured_conv_id))
                else:
                    asyncio.create_task(self._ensure_api_title(captured_conv_id))

    async def stream_openai_chunks(
        self,
        prompt: str,
        conversation_id: Optional[str] = None,
        model: Optional[str] = None,
        mode: Optional[str] = None,
        effort: Optional[str] = None,
        cwd: Optional[str] = None,
        dangerously_skip_permissions: Optional[bool] = None,
        add_dirs: Optional[List[str]] = None,
        cleanup_dirs: Optional[List[str]] = None,
        auto_cleanup_conversation: Optional[bool] = None,
        rotator_pool: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """
        Stream responses formatted as OpenAI-compatible SSE data chunks.
        Ends with data: [DONE] block.
        """
        chat_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        resolved_model, _ = self._resolve_model_and_effort(model, effort)
        effective_model = resolved_model or self.settings.default_model
        created_time = int(time.time())

        # Yield an initial empty chunk to confirm stream establishment immediately
        yield format_openai_chunk(
            chat_id=chat_id,
            model=effective_model,
            delta_content="",
            created=created_time,
        )

        accumulated_text = ""
        current_conv_id = conversation_id

        async for event in self.stream_raw_events(
            prompt=prompt,
            conversation_id=conversation_id,
            model=model,
            mode=mode,
            effort=effort,
            cwd=cwd,
            dangerously_skip_permissions=dangerously_skip_permissions,
            add_dirs=add_dirs,
            cleanup_dirs=cleanup_dirs,
            auto_cleanup_conversation=auto_cleanup_conversation,
            rotator_pool=rotator_pool,
        ):
            event_type = event.get("event")

            if event_type == "init":
                current_conv_id = event.get("conversation_id")

            elif event_type == "step_update":
                update = event.get("step_update", {})
                step_type = update.get("step_type")
                text_delta = update.get("text_delta")

                if text_delta and step_type == "agent_response":
                    accumulated_text += text_delta
                    yield format_openai_chunk(
                        chat_id=chat_id,
                        model=effective_model,
                        delta_content=text_delta,
                        created=created_time,
                    )

            elif event_type == "result":
                result = event.get("result", {})
                res_usage = result.get("usage", {})
                usage = {
                    "prompt_tokens": res_usage.get("input_tokens", 0),
                    "completion_tokens": res_usage.get("output_tokens", 0),
                    "total_tokens": res_usage.get("total_tokens", 0),
                }

                yield format_openai_chunk(
                    chat_id=chat_id,
                    model=effective_model,
                    finish_reason="stop",
                    usage=usage,
                    created=created_time,
                )

            elif event_type == "error":
                err = event.get("error", {})
                err_msg = f"\n[Error: {err.get('message', 'Unknown CLI error')}]"
                yield format_openai_chunk(
                    chat_id=chat_id,
                    model=effective_model,
                    delta_content=err_msg,
                    finish_reason="stop",
                    created=created_time,
                )

        yield format_openai_done()

    async def run_sync(
        self,
        prompt: str,
        conversation_id: Optional[str] = None,
        model: Optional[str] = None,
        mode: Optional[str] = None,
        effort: Optional[str] = None,
        cwd: Optional[str] = None,
        dangerously_skip_permissions: Optional[bool] = None,
        add_dirs: Optional[List[str]] = None,
        cleanup_dirs: Optional[List[str]] = None,
        auto_cleanup_conversation: Optional[bool] = None,
        rotator_pool: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Execute agy and collect full response synchronously.
        """
        chat_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        resolved_model, _ = self._resolve_model_and_effort(model, effort)
        effective_model = resolved_model or self.settings.default_model
        created_time = int(time.time())

        full_content = ""
        resolved_conv_id = conversation_id
        usage: Dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        status = "SUCCESS"

        async for event in self.stream_raw_events(
            prompt=prompt,
            conversation_id=conversation_id,
            model=model,
            mode=mode,
            effort=effort,
            cwd=cwd,
            dangerously_skip_permissions=dangerously_skip_permissions,
            add_dirs=add_dirs,
            cleanup_dirs=cleanup_dirs,
            auto_cleanup_conversation=auto_cleanup_conversation,
            rotator_pool=rotator_pool,
        ):
            event_type = event.get("event")
            if event_type == "init":
                resolved_conv_id = event.get("conversation_id", resolved_conv_id)
            elif event_type == "step_update":
                update = event.get("step_update", {})
                text_delta = update.get("text_delta")
                if text_delta and update.get("step_type") == "agent_response":
                    full_content += text_delta
            elif event_type == "result":
                res = event.get("result", {})
                status = res.get("status", "SUCCESS")
                res_usage = res.get("usage", {})
                usage = {
                    "prompt_tokens": res_usage.get("input_tokens", 0),
                    "completion_tokens": res_usage.get("output_tokens", 0),
                    "total_tokens": res_usage.get("total_tokens", 0),
                }
            elif event_type == "error":
                status = "ERROR"
                err_msg = event.get("error", {}).get("message", "Unknown error")
                full_content += f"\n[Error: {err_msg}]"

        return {
            "id": chat_id,
            "object": "chat.completion",
            "created": created_time,
            "model": effective_model,
            "conversation_id": resolved_conv_id,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": full_content,
                    },
                    "finish_reason": "stop" if status == "SUCCESS" else "error",
                }
            ],
            "usage": usage,
        }

    async def list_models(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """
        Query available models from agy CLI or return cached model list.
        Falls back to FALLBACK_MODELS on CLI failure without permanently pinning stale cache.
        """
        if self._cached_models and not force_refresh:
            return self._cached_models

        try:
            proc = await asyncio.create_subprocess_exec(
                self._resolve_agy_binary(),
                "models",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode == 0:
                lines = stdout.decode("utf-8", errors="replace").splitlines()
                parsed = []
                for line in lines:
                    # Clean ANSI escape codes, terminal spinner characters, and extra whitespace
                    cleaned = self.ANSI_ESCAPE_RE.sub("", line)
                    cleaned = re.sub(r"^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏\s]+", "", cleaned).strip()
                    if not cleaned or "Fetching available models" in cleaned:
                        continue
                    parts = cleaned.split(maxsplit=1)
                    if len(parts) >= 1:
                        model_id = parts[0]
                        display_name = parts[1] if len(parts) > 1 else model_id
                        parsed.append({"id": model_id, "name": display_name})
                if parsed:
                    self._cached_models = parsed
                    return parsed
        except Exception as exc:
            logger.warning("[Bridge] Failed to fetch models via agy CLI: %s. Using fallback.", exc)

        return [dict(m) for m in self.FALLBACK_MODELS]


bridge = AgyBridge()
