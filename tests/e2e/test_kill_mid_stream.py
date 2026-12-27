"""PRD-025 STORY-013: kill the process mid-stream and count the rows (H1, Section 11).

The writer is a real process of its own, against the stub upstream (`delay_ms: 200`, a
reply of about 40 s), and it is killed once content has reached the reader: 20 runs
through `/v1` (the reader is this test, the writer is `uvicorn app.main:app`) and 20
through the chat UI's sink (`tests/e2e/_kill_chat_child.py`). With
`AUDIT_STREAM_WRITE_AHEAD` on, each run leaves exactly one row for its
`completion_id`, `open`, owned by the killed pid; a forced-clock sweep then reads all
of them `incomplete`. The control kills the same way with the switch off and finds no
row, so a pass means the write-ahead did it.

Asserted nowhere, on purpose: the reasoning columns (an `open` row may say
`reasoning_shown` with no hash).

Run (skipped without `--run-e2e`), on a database nothing else is using:

    docker run -d --name harness-pg-e2e025-013 -p 8091:5432 -e POSTGRES_PASSWORD=harness postgres:17.11
    HARNESS_E2E_DATABASE_URL=postgresql://postgres:harness@127.0.0.1:8091/postgres \\
        PYTHONUTF8=1 python -m pytest tests/e2e/test_kill_mid_stream.py --run-e2e -v
"""

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from tests.e2e import _live
from tests.e2e._opencode_realtime import roles_json

pytestmark = pytest.mark.e2e

_RECIPE = (
    "docker run -d --name harness-pg-e2e025-013 -p 8091:5432 -e POSTGRES_PASSWORD=harness "
    "postgres:17.11, then "
    "HARNESS_E2E_DATABASE_URL=postgresql://postgres:harness@127.0.0.1:8091/postgres"
)
_CHILD = Path(__file__).with_name("_kill_chat_child.py")
_MODEL = "gpt-4"
_NONCE = secrets.token_hex(4)
_RUNS = 20
_CONTROL_RUNS = 2
_AT_A_TIME = 5
_START_TIMEOUT = 180  # an import plus a boot, five at once
_LINE_TIMEOUT = 120
# About 4 KB in pieces of 20 characters every 200 ms: the stream outlives the kill by far.
_REPLY = "The answer goes on for a while yet. " * 110
_SWEEP = (
    "import sys\n"
    "from app.db.database import STALE_STREAM_ERROR, sweep_stale_stream_rows\n"
    "print(sweep_stale_stream_rows(sys.argv[1], STALE_STREAM_ERROR))\n"
)


def _registry(base_url: str) -> str:
    """One provider that streams: legacy mode never does (PRD-021 OD1)."""
    return (
        "version: 1\n"
        f"default_model: {_MODEL}\n"
        "providers:\n"
        "  - name: stub\n"
        "    type: openai_compatible\n"
        f"    base_url: {base_url}\n"
        "    trust: internal\n"
        "    usage_missing: estimate\n"
        "    models:\n"
        f"      - id: {_MODEL}\n"
        "        capabilities: {streaming: true}\n"
    )


class _World:
    """The stub, the database and the two users every run shares."""

    def __init__(self, cwd: Path, env_base: dict) -> None:
        self.cwd = cwd
        self.env_base = env_base
        self.users: dict = {}  # "on"/"off" -> (user_id, token)

    def env(self, switch: str, run_dir: Path, **extra) -> dict:
        """A writer's environment: its own journal directory and the switch."""
        return {
            **self.env_base,
            "AUDIT_STREAM_WRITE_AHEAD": "true" if switch == "on" else "false",
            "AUDIT_BUFFER_DIR": str(run_dir / "audit-buffer"),
            **extra,
        }

    def run_child(self, *args: str):
        return _live.run_child(self.cwd, self.env_base, *args)


def _kill(proc: subprocess.Popen, pid: int) -> None:
    """Kill the interpreter `pid`, then whatever launched it.

    `pid` is the one our own child reported: on Windows a venv's `python.exe` is a
    launcher and the interpreter is its child. `SIGTERM` is `TerminateProcess` there,
    which is as final as `SIGKILL`: nothing in the process runs again.
    """
    try:
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    finally:
        _live.kill_tree(proc)


class _Lines:
    """A child's stdout, read on a thread so that every wait has a timeout."""

    def __init__(self, stream) -> None:
        self.lines: list = []
        self._changed = threading.Condition()
        self._closed = False
        threading.Thread(target=self._drain, args=(stream,), daemon=True).start()

    def _drain(self, stream) -> None:
        for line in stream:
            with self._changed:
                self.lines.append(line.split())
                self._changed.notify_all()
        with self._changed:
            self._closed = True
            self._changed.notify_all()

    def wait_for(self, word: str, timeout: float) -> list:
        """The words after `word` on the first line that starts with it."""
        def found():
            return next((line for line in self.lines if line and line[0] == word), None)

        with self._changed:
            self._changed.wait_for(lambda: found() is not None or self._closed, timeout)
            line = found()
        assert line is not None, f"the child printed no {word!r} line; it printed {self.lines[-5:]}"
        return line[1:]


def _kill_chat_run(world: _World, switch: str, run_dir: Path, prompt: str) -> tuple:
    """One send, killed after its first content. Returns `(completion_id, pid)`."""
    user_id, token = world.users[switch]
    env = world.env(switch, run_dir, KILL_CHILD_TOKEN=token, ADMIN_TOKEN=secrets.token_urlsafe(16))
    with open(run_dir / "child.log", "w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(_CHILD), user_id, _MODEL, prompt],
            cwd=str(world.cwd), env=env, stdout=subprocess.PIPE, stderr=log,
            text=True, encoding="utf-8", errors="replace",
            start_new_session=os.name != "nt",
        )
    try:
        lines = _Lines(proc.stdout)
        pid = int(lines.wait_for("pid", _START_TIMEOUT)[0])
        completion_id = lines.wait_for("completion", _START_TIMEOUT)[0]
        lines.wait_for("content", _LINE_TIMEOUT)
        assert not any(line == ["finished"] for line in lines.lines), "the send ended before the kill"
        _kill(proc, pid)
        assert proc.returncode != 0
        return completion_id, pid
    finally:
        if proc.poll() is None:
            _live.kill_tree(proc)


def _start_api(world: _World, env: dict, run_dir: Path) -> tuple:
    """`uvicorn app.main:app` on a free port, healthy. Returns `(proc, port, pid)`.

    One more try if it exits first: another run may have taken the port in between.
    """
    log_path = run_dir / "uvicorn.log"
    for attempt in (1, 2):
        port = _live.free_port()
        with open(log_path, "w", encoding="utf-8") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app", "--app-dir", str(_live.REPO_ROOT),
                 "--host", "127.0.0.1", "--port", str(port)],
                cwd=str(world.cwd), env=env, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=os.name != "nt",
            )
        try:
            deadline = time.monotonic() + _START_TIMEOUT
            while proc.poll() is None:
                try:
                    if httpx.get(f"http://127.0.0.1:{port}/health", timeout=2).status_code == 200:
                        text = log_path.read_text(encoding="utf-8", errors="replace")
                        pid = int(re.search(r"Started server process \[(\d+)\]", text).group(1))
                        return proc, port, pid
                except httpx.HTTPError:
                    pass
                assert time.monotonic() < deadline, f"uvicorn did not answer /health in {_START_TIMEOUT} s"
                time.sleep(0.3)
        except BaseException:
            _live.kill_tree(proc)
            raise
    pytest.fail("uvicorn exited before /health answered:\n" + log_path.read_text(encoding="utf-8", errors="replace"))


def _kill_v1_run(world: _World, switch: str, run_dir: Path, prompt: str) -> tuple:
    """One `/v1` stream, killed after its first content. Returns `(completion_id, pid)`."""
    _, token = world.users[switch]
    env = world.env(switch, run_dir, ADMIN_TOKEN=secrets.token_urlsafe(16))
    proc, port, pid = _start_api(world, env, run_dir)
    try:
        completion_id = None
        with httpx.stream(
            "POST", f"http://127.0.0.1:{port}/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": _MODEL, "stream": True, "messages": [{"role": "user", "content": prompt}]},
            timeout=_LINE_TIMEOUT,
        ) as response:
            assert response.status_code == 200, response.read()
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                assert line != "data: [DONE]", "the stream ended before the kill"
                chunk = json.loads(line[len("data:"):])
                if any((choice.get("delta") or {}).get("content") for choice in chunk.get("choices") or []):
                    completion_id = chunk["id"]
                    _kill(proc, pid)
                    break
        assert completion_id is not None, "no content chunk arrived"
        assert proc.returncode != 0
        assert _live.port_closed_within(port, 10), f"something still listens on :{port}"
        return completion_id, pid
    finally:
        if proc.poll() is None:
            _live.kill_tree(proc)


_KILLS = {"v1": _kill_v1_run, "chat": _kill_chat_run}


def _runs(world: _World, ingress: str, switch: str, count: int) -> tuple:
    """`count` kills, a few at a time. Returns `(killed, failures)`."""
    def one(number: int):
        run_dir = world.cwd / f"{ingress}-{switch}-{number}"
        run_dir.mkdir()
        prompt = f"kill run {_NONCE} {ingress} {switch} {number}: tell me a long story"
        try:
            return _KILLS[ingress](world, switch, run_dir, prompt), None
        except Exception as exc:  # collected: one bad run must not hide the other 19
            return None, f"{ingress} run {number}: {type(exc).__name__}: {exc}"

    with ThreadPoolExecutor(_AT_A_TIME) as pool:
        results = list(pool.map(one, range(count)))
    return [r for r, _ in results if r], [f for _, f in results if f]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    db_url = _live.resolve_e2e_db_url(_RECIPE)
    cwd = tmp_path_factory.mktemp("e2e025-013")  # no `.env`, so no child reads the developer's
    script = cwd / "stub.json"
    script.write_text(
        json.dumps({"default": {"content": _REPLY, "stream": {"chunk_chars": 20, "delay_ms": 200}}}),
        encoding="utf-8",
    )
    with _live.start_stub(script, cwd) as stub:
        registry = cwd / "providers.yaml"
        registry.write_text(_registry(stub.base), encoding="utf-8")
        roles = cwd / "roles.json"
        roles.write_text(roles_json(), encoding="utf-8")
        env_base = _live.child_env(
            db_url,
            PYTHONUTF8="1",
            PROVIDERS_FILE=str(registry),
            OPENROUTER_API_KEY="",
            ADMIN_TOKEN=secrets.token_urlsafe(16),
            RBAC_ENABLED="true",
            RBAC_ROLES_FILE=str(roles),
            STREAMING_ENABLED="true",
            V1_ENABLED="true",
            USAGE_LIMITS_ENABLED="false",
            PII_REDACTION_ENABLED="false",
        )
        made = _World(cwd, env_base)
        for switch in ("on", "off"):  # before any server: startup refuses an empty users table
            user_id = f"rt-{switch}-{_NONCE}"
            made.users[switch] = (user_id, _live.create_user(made.run_child, user_id, "user"))
        yield made


@pytest.fixture(scope="module")
def killed(world):
    """The 40 kills, the rows they left, the sweep and the rows after it, in that order."""
    started = time.monotonic()
    result = {ingress: _runs(world, ingress, "on", _RUNS) for ingress in _KILLS}
    user_id = world.users["on"][0]
    result["rows"] = _live.dump_rows(world.run_child, user_id)
    later = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sweep = world.run_child("-c", _SWEEP, later)
    assert sweep.returncode == 0, sweep.stderr
    result["swept"] = int(sweep.stdout.split()[-1])
    result["after"] = _live.dump_rows(world.run_child, user_id)
    print(f"\n40 kills, rows and sweep: {time.monotonic() - started:.0f} s")
    return result


def _assert_one_open_row_each(killed, ingress: str) -> None:
    runs, failures = killed[ingress]
    assert failures == []
    assert len(runs) == _RUNS and len({completion_id for completion_id, _ in runs}) == _RUNS
    wrong = []
    for completion_id, pid in runs:
        rows = [row for row in killed["rows"] if row["completion_id"] == completion_id]
        if len(rows) != 1:
            wrong.append((completion_id, f"{len(rows)} rows"))
            continue
        (row,) = rows
        found = (row["stream_state"], bool(row["success"]), row["ingress"])
        if found != ("open", False, ingress):
            wrong.append((completion_id, found))
        elif not (completion_id.startswith("chatcmpl-harness-rt-") and row["stream_owner"].endswith(f":{pid}")):
            wrong.append((completion_id, row["stream_owner"], pid))  # the killed process wrote it
    assert wrong == [], f"{_RUNS - len(wrong)} of {_RUNS} runs left one open row"
    print(f"\n{ingress}: {_RUNS} of {_RUNS} kills left exactly one open row")


def test_v1_20_of_20(killed):
    _assert_one_open_row_each(killed, "v1")


def test_chat_sink_20_of_20(killed):
    _assert_one_open_row_each(killed, "chat")


def test_a_forced_clock_sweep_reads_all_40_incomplete(killed):
    ids = {completion_id for ingress in _KILLS for completion_id, _ in killed[ingress][0]}
    assert len(ids) == len(killed["rows"]) == len(killed["after"]) == 2 * _RUNS  # none missing or doubled
    assert {row["completion_id"] for row in killed["after"]} == ids
    assert [row["stream_state"] for row in killed["after"]] == ["incomplete"] * (2 * _RUNS)
    assert not any(row["success"] for row in killed["after"])
    assert killed["swept"] >= 2 * _RUNS


@pytest.mark.parametrize("ingress", _KILLS)
def test_control_with_the_switch_off_a_kill_leaves_no_row(world, ingress):
    """The same kill, content already read, and nothing recorded: what the switch is for."""
    runs, failures = _runs(world, ingress, "off", _CONTROL_RUNS)

    assert failures == [] and len(runs) == _CONTROL_RUNS
    assert _live.dump_rows(world.run_child, world.users["off"][0]) == []
