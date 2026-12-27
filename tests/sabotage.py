"""Mutation sweep: break one rule at a time and require the suite to notice.

A mutation that SURVIVES (the suite still passes) is a gap in the suite. Most mutations are made
from the source itself, so a new guard is swept without anyone adding it here:

- every `if` never taken, and every filter in a comprehension let through
- every part of an `and` or an `or` left out
- every transition of the state machines removed

`MORE` holds what those cannot express, and `EQUIVALENT` the ones that change nothing a caller
can see, each with why.

    python tests/sabotage.py                # everything, about 1400 runs of the suite
    python tests/sabotage.py chat.py 300    # one file, from line 300
    python tests/sabotage.py 2/8            # the second of eight parts, as CI does

Runs happen in copies, so the working tree is never touched. A verdict is the suite's exit code,
never its output: 1 is caught, a run that never ends is caught, anything else proves nothing.
"""

from __future__ import annotations

import ast
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = Path("src") / "fancy_chat"
TIMEOUT = 90

# (file, find, replace). `find` must occur exactly once.
MORE: list[tuple[str, str, str]] = [
    ("chat.py", '            event_actor["label"] = label', "            pass"),
    ("chat.py", '"actor": event_actor,', '"actor": dict(actor),'),
    ("asgi.py", "async with asyncio.timeout(seconds):", "async with asyncio.timeout(None):"),
    ("asgi.py", 'async with asyncio.timeout(limits["body_timeout_ms"] / 1000):', "async with asyncio.timeout(None):"),
    ("asgi.py", "if self._open[who] >= self", "if self._open[who] > self"),
    ("asgi.py", "            self._open[who] -= 1\n", ""),
    ("asgi.py", "                await self.chat.aclose()\n", ""),
    ("asgi.py", '{"error": "chat.error"}', '{"error": str(error)}'),
    (
        "asgi.py",
        'segments = [unquote(segment, errors="strict") for segment in segments]',
        'segments = unquote("/".join(segments), errors="strict").split("/")',
    ),
    (
        "asgi.py",
        "                raise _ClientGoneError\n            await serve",
        "                pass\n            await serve",
    ),
    (
        "chat.py",
        "await _settle(access(request, thread_id, ability)) is not True",
        "not await _settle(access(request, thread_id, ability))",
    ),
    (
        "chat.py",
        "await _settle(hook(request, thread_id, clone(part), dict(actor))) is not True",
        "not await _settle(hook(request, thread_id, clone(part), dict(actor)))",
    ),
    ("chat.py", "given.get(name) is True for", "bool(given.get(name)) for"),
    ("chat.py", "return await asyncio.shield(self._spawn(work))", "return await work"),
    ("chat.py", "        await self._authorize(request, thread_id, ability)\n", ""),
    (
        "chat.py",
        '            thread_id = await self._locate(approval_id, "approval")\n            await self._authorize(request, thread_id, "decide")\n',
        '            thread_id = await self._locate(approval_id, "approval")\n',
    ),
    (
        "chat.py",
        '            thread_id = await self._locate(question_id, "question")\n            await self._authorize(request, thread_id, "decide")\n',
        '            thread_id = await self._locate(question_id, "question")\n',
    ),
    (
        "chat.py",
        '        await self._authorize(request, thread_id, "decide")\n        message_id',
        "        message_id",
    ),
    ("chat.py", '            await self._authorize(request, action.thread_id, "write")\n', ""),
    (
        "chat.py",
        "            self._require_human(actor)\n            thread_id = await self._locate(approval_id",
        "            thread_id = await self._locate(approval_id",
    ),
    (
        "chat.py",
        "            self._require_human(actor)\n            thread_id = await self._locate(question_id",
        "            thread_id = await self._locate(question_id",
    ),
    ("chat.py", "            self._require_human(actor)\n            action =", "            action ="),
    ("chat.py", "return self.now() >= (parse_ms(deadline) or 0)", "return self.now() > (parse_ms(deadline) or 0)"),
    ("chat.py", "if self.now() >= action.deadline_ms:", "if self.now() > action.deadline_ms:"),
    ("chat.py", 'self.now() - last_ms >= rules["timeout_ms"]', 'self.now() - last_ms > rules["timeout_ms"]'),
    ("chat.py", '_OUTCOME_FIELDS = ("decidedBy", "decision", "optionId", "note", "error")', "_OUTCOME_FIELDS = ()"),
    ("chat.py", 'if key not in ("answeredBy", "values", "notes")', "if True"),
    ("chat.py", 'claim_undo(action_id, "reverting", "open")', 'claim_undo(action_id, "reverting", "failed")'),
    (
        "chat.py",
        'claim_undo(action.action_id, "committing", "open")',
        'claim_undo(action.action_id, "committing", "failed")',
    ),
    ("chat.py", '            origin = "server"\n', ""),
    ("chat.py", 'page.events[: poll["limit"] - 1]', "page.events"),
    (
        "chat.py",
        'wait = min(poll["wait_ms"] if wait_ms is None else max(0, wait_ms), poll["max_wait_ms"])',
        'wait = poll["wait_ms"] if wait_ms is None else max(0, wait_ms)',
    ),
    ("chat.py", 'while len(self._threads) > self.config["limits"]["cached_threads"]:', "while False:"),
    ("chat.py", '"backend.timeout" if clock.expired() else "backend.error"', "str(error)"),
    ("chat.py", 'await self._end_turn(run, "fail", "chat.error")', 'await self._end_turn(run, "fail", str(error))'),
    ("chat.py", 'raise ChatError("undo.revert", 500) from None', "raise ChatError(str(error), 500) from None"),
    ("chat.py", 'ok, error = False, "apply.exception"', "ok, error = False, str(raised)"),
    ("chat.py", "data.update(output=output[:most], truncated=True)", "data.update(output=output[:most])"),
    (
        "chat.py",
        'min(rules["default_ms"] if window_ms is None else window_ms, rules["max_ms"])',
        'rules["default_ms"] if window_ms is None else window_ms',
    ),
    ("chat.py", 'asyncio.timeout(self.config["turn"]["timeout_ms"] / 1000)', "asyncio.timeout(None)"),
    ("chat.py", 'asyncio.timeout(rules["timeout_ms"] / 1000)', "asyncio.timeout(None)"),
    ("chat.py", "asyncio.timeout(wait / 1000 + _CANCEL_GRACE)", "asyncio.timeout(None)"),
    ("chat.py", 'result.get("ok") is True', 'bool(result.get("ok"))'),
    (
        "chat.py",
        '"actor": {"kind": "agent", "id": actor["id"]}, "turnId": run.turn_id',
        '"actor": {"kind": "agent", "id": actor["id"]}, "turnId": raw.get("turnId")',
    ),
    ("chat.py", '            data["turnId"] = run.turn_id\n', ""),
    ("chat.py", "return clone(state)  # type: ignore[no-any-return]\n        if at", "return state\n        if at"),
    ("chat.py", 'text[: rules["max_input_chars"]]', "text"),
    ("config.py", "config = copy.deepcopy(DEFAULT_CONFIG)", "config = DEFAULT_CONFIG"),
    ("config.py", "if not least <= value <= most:", "if not least <= value:"),
    ("wire.py", "allow_nan=False", "allow_nan=True"),
    ("wire.py", "        text.encode()\n", ""),
    ("wire.py", "        if depth < 1:", "        if depth < 0:"),
    ("wire.py", "    except RecursionError as error:\n        raise", "    except KeyError as error:\n        raise"),
    ("sqlite.py", '"IMMEDIATE" if write else "DEFERRED"', '"DEFERRED"'),
    ("sqlite.py", 'db.execute("ROLLBACK")', 'db.execute("COMMIT")'),
    ("sqlite.py", "AND claimed < ?", "AND claimed <= ?"),
    ("sqlite.py", "deadline_ms <= ? ORDER BY deadline_ms LIMIT", "deadline_ms <= ? ORDER BY id LIMIT"),
    ("sqlite.py", "deadline_ms <= ?", "deadline_ms < ?"),
    ("store.py", "turns.get(turn_id, seq) >= seq", "turns.get(turn_id, seq) > seq"),
    ("store.py", "a.deadline_ms <= now_ms", "a.deadline_ms < now_ms"),
    ("store.py", "return sorted(due, key=lambda action: action.deadline_ms)[:limit]", "return due[:limit]"),
    ("parts.py", "_check(child, origin, limits, depth + 1)", "_check(child, origin, limits, depth)"),
    ("parts.py", '("Cc", "Cf", "Zl", "Zp")', '("Cc",)'),
    ("parts.py", '"attachment.size" if part["size"] > max_bytes', '"attachment.size" if part["size"] >= max_bytes'),
    ("parts.py", "if len(parts) > limits.max_parts:", "if len(parts) >= limits.max_parts:"),
    ("parts.py", "    except ValueError:", "    except KeyError:"),
    ("projection.py", "    except (AttributeError, KeyError, TypeError, ValueError):", "    except AttributeError:"),
    ("chat.py", '    "thread.",\n', ""),
    ("chat.py", '    "turn.started",\n', ""),
    ("chat.py", '    "delivery.changed",\n', ""),
    ("chat.py", '    "approval.decided",\n', ""),
    ("chat.py", '    "approval.applied",\n', ""),
    ("chat.py", '    "approval.withdrawn",\n', ""),
    ("chat.py", '    "question.answered",\n', ""),
    ("chat.py", '    "undo.",\n', ""),
    ("chat.py", '    "suggestions.updated",\n', ""),
    ("chat.py", '    "x-fancy-chat.",\n', ""),
]

# (file, the mutation as printed, why nothing can notice). Every one must still be generated.
EQUIVALENT: list[tuple[str, str, str]] = [
    ("chat.py", "without access is None", "resolve_actor has refused an unbound access hook already"),
    ("chat.py", 'without not typed["enabled"]', "match_typed_approval asks as well; this only saves the work"),
    ("chat.py", "without 0", "False is 0"),
    (
        "sqlite.py",
        "without error.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY",
        "another error is raised too, only later",
    ),
    ("projection.py", "never move is None", "unpacking None raises, which apply_event counts the same way"),
    ("parts.py", "without depth == 1", "a part inside is never larger than the one that holds it"),
]


@dataclass(frozen=True)
class Mutation:
    file: str
    line: int
    what: str
    source: bytes

    def __str__(self) -> str:
        return f"{self.file}:{self.line}: {self.what}"


def of_python(file: str) -> list[Mutation]:
    source = (ROOT / PACKAGE / file).read_bytes()
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    found = []

    def swap(node: ast.expr, value: str, kind: str) -> None:
        assert node.end_lineno is not None
        assert node.end_col_offset is not None
        start = starts[node.lineno - 1] + node.col_offset
        end = starts[node.end_lineno - 1] + node.end_col_offset
        text = " ".join(source[start:end].decode().split())
        changed = source[:start] + value.encode() + source[end:]
        found.append(Mutation(file, node.lineno, f"{kind} {text}", changed))

    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.If | ast.IfExp):
            swap(node.test, "False", "never")
        elif isinstance(node, ast.comprehension):
            for test in node.ifs:
                swap(test, "True", "always")
        elif isinstance(node, ast.BoolOp):
            for value in node.values:
                swap(value, "True" if isinstance(node.op, ast.And) else "False", "without")
    return sorted(found, key=lambda mutation: mutation.line)


def of_machines() -> list[Mutation]:
    file = "machines.json"
    whole = (ROOT / PACKAGE / file).read_text(encoding="utf-8")
    found = []
    for name, machine in json.loads(whole).items():
        for index, move in enumerate(machine.get("transitions", []) if isinstance(machine, dict) else []):
            changed = json.loads(whole)
            del changed[name]["transitions"][index]
            what = f"without {name}: {move['from']} {move['action']}"
            found.append(Mutation(file, 0, what, json.dumps(changed).encode()))
    return found


def by_hand() -> list[Mutation]:
    found = []
    for file, find, replace in MORE:
        source = (ROOT / PACKAGE / file).read_bytes().decode()
        if source.count(find) != 1:
            raise SystemExit(f"STALE: this occurs {source.count(find)} times in {file}: {find}")
        line = source[: source.index(find)].count("\n") + 1
        what = f"{' '.join(find.split())} -> {' '.join(replace.split())}"
        found.append(Mutation(file, line, what, source.replace(find, replace).encode()))
    return found


def run_suite(copy: Path) -> int | None:
    """The suite's exit code in a copy, or None when it never ended."""
    with (copy / "suite.log").open("wb") as log:
        try:
            return subprocess.call(
                [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider"],
                cwd=copy,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=TIMEOUT,
                env={
                    **os.environ,
                    "PYTHONPATH": str(copy / "src"),
                    "PYTHONIOENCODING": "utf-8",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "FANCY_CHAT_SABOTAGE": "1",
                },
            )
        except subprocess.TimeoutExpired:
            return None


def main(only: str | None = None, first: int = 0) -> int:
    mutations = [m for path in sorted((ROOT / PACKAGE).glob("*.py")) for m in of_python(path.name)]
    mutations += of_machines() + by_hand()
    known = {(file, what) for file, what, _ in EQUIVALENT}
    if stale := known - {(m.file, m.what) for m in mutations}:
        raise SystemExit(f"STALE: no such mutation: {sorted(stale)}")
    mutations = [m for m in mutations if (m.file, m.what) not in known]
    if only is not None and "/" in only:
        part, parts = map(int, only.split("/"))
        mutations = mutations[part - 1 :: parts]
    elif only is not None:
        mutations = [m for m in mutations if m.file == only and m.line >= first]

    jobs = max(1, min(10, os.cpu_count() or 1))
    with tempfile.TemporaryDirectory(prefix="fancy-chat-sweep-") as temp:
        copies: queue.Queue[Path] = queue.Queue()
        skip = shutil.ignore_patterns(".git", ".venv", ".*_cache", "__pycache__", "dist")
        for number in range(jobs):
            copies.put(Path(shutil.copytree(ROOT, Path(temp) / str(number), ignore=skip)))

        copy = copies.get()
        code = run_suite(copy)
        copies.put(copy)
        if code != 0:
            print("The unmutated suite fails; fix that before reading any mutation result.")
            return 1

        def attempt(mutation: Mutation) -> int | None:
            copy = copies.get()
            target = copy / PACKAGE / mutation.file
            original = target.read_bytes()
            try:
                target.write_bytes(mutation.source)
                verdict = run_suite(copy)
                # A busy machine can stall a run once. A loop that never ends does it again.
                return run_suite(copy) if verdict is None else verdict
            finally:
                target.write_bytes(original)
                copies.put(copy)

        survived = hung = 0
        with ThreadPoolExecutor(jobs) as pool:
            for mutation, verdict in zip(mutations, pool.map(attempt, mutations), strict=True):
                if verdict is None:
                    hung += 1
                    print(f"never ended  {mutation}", flush=True)
                elif verdict != 1:
                    survived += 1
                    print(f"SURVIVED ({verdict}) {mutation}", flush=True)
    print(
        f"{len(mutations) - survived} of {len(mutations)} mutations caught ({hung} never ended), {len(EQUIVALENT)} equivalent"
    )
    return 1 if survived or not mutations else 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:2], *map(int, sys.argv[2:3])))
