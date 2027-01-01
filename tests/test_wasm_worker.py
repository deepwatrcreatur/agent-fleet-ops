"""Tests for the wasmtime Work Unit backend. Modules are assembled from WAT on the fly."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from afo import wasm_runner
from afo.backends.postgres import PostgresWorkQueue
from afo.wasm_runner import execute_wasm_work_unit, parse_wasm_work_unit, resolve_confined
from afo.work_units import WorkUnitError, execute_work_unit, parse_work_unit

CLI = ROOT / "bin" / "afo-wasm-worker"
SCHEMA = ROOT / "sql" / "work_units.sql"
HAS_WASM = all(shutil.which(b) for b in ("wasmtime", "wat2wasm"))
HAS_POSTGRES = all(shutil.which(b) for b in ("initdb", "pg_ctl", "psql"))

WASI = '(import "wasi_snapshot_preview1" '
FD_WRITE = WASI + '"fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))'
PROC_EXIT = WASI + '"proc_exit" (func $proc_exit (param i32)))'

LOOP_WAT = '(module (memory (export "memory") 1) (func (export "_start") (loop br 0)))'
TRAP_WAT = '(module (memory (export "memory") 1) (func (export "_start") unreachable))'
BIG_MEMORY_WAT = '(module (memory (export "memory") 100) (func (export "_start")))'


def print_wat(text: str, *, fd: int = 1, exit_code: int = 0, forever: bool = False) -> str:
    data = "".join(f"\\{b:02x}" for b in text.encode())
    write = f"(drop (call $fd_write (i32.const {fd}) (i32.const 0) (i32.const 1) (i32.const 8)))"
    body = f"(loop {write} br 0)" if forever else f"{write} (call $proc_exit (i32.const {exit_code}))"
    return f"""(module {FD_WRITE} {PROC_EXIT}
      (memory (export "memory") 2)
      (data (i32.const 0) "\\10\\00\\00\\00") (data (i32.const 16) "{data}")
      (func (export "_start") (i32.store (i32.const 4) (i32.const {len(text.encode())})) {body}))"""


# Prints its environment block.
ENV_WAT = f"""(module {FD_WRITE}
  {WASI}"environ_sizes_get" (func $sizes (param i32 i32) (result i32)))
  {WASI}"environ_get" (func $get (param i32 i32) (result i32)))
  (memory (export "memory") 4)
  (func (export "_start")
    (drop (call $sizes (i32.const 0) (i32.const 12)))
    (drop (call $get (i32.const 1024) (i32.const 65536)))
    (i32.store (i32.const 8) (i32.const 65536))
    (drop (call $fd_write (i32.const 1) (i32.const 8) (i32.const 1) (i32.const 20)))))"""


def open_wat(path: str, *, create: bool = False) -> str:
    """Open path in the first preopened directory (fd 3) and print it, or exit with 3 on failure."""
    oflags, rights = (1, 64) if create else (0, 2)
    return f"""(module {FD_WRITE} {PROC_EXIT}
      {WASI}"path_open" (func $open (param i32 i32 i32 i32 i32 i64 i64 i32 i32) (result i32)))
      {WASI}"fd_read" (func $read (param i32 i32 i32 i32) (result i32)))
      (memory (export "memory") 1)
      (data (i32.const 16) "{path}")
      (func (export "_start")
        (if (call $open (i32.const 3) (i32.const 1) (i32.const 16) (i32.const {len(path)})
              (i32.const {oflags}) (i64.const {rights}) (i64.const 0) (i32.const 0) (i32.const 8))
          (then (call $proc_exit (i32.const 3))))
        (i32.store (i32.const 0) (i32.const 1024))
        (i32.store (i32.const 4) (i32.const 4096))
        (drop (call $read (i32.load (i32.const 8)) (i32.const 0) (i32.const 1) (i32.const 4)))
        (drop (call $fd_write (i32.const {2 if create else 1}) (i32.const 0) (i32.const 1) (i32.const 12)))))"""


def wasm_spec(*steps: dict, **fields) -> dict:
    steps = tuple({"id": f"s{i}", "kind": "wasm", "module": "m.wasm", **s} for i, s in enumerate(steps or ({},)))
    return {"work_unit_id": "wu-wasm", "task_ref": "afo-wfz", "runtime": "wasm", "steps": list(steps), **fields}


class TestWasmSpec(unittest.TestCase):
    """Needs neither wasmtime nor wabt."""

    def test_defaults_and_round_trip(self) -> None:
        step = parse_wasm_work_unit(wasm_spec()).steps[0]
        self.assertEqual((step.fuel, step.timeout_s, step.max_memory_mb), (1_000_000, 30, None))
        self.assertEqual((step.preopen_dirs, dict(step.env)), ((), {}))

        spec = parse_wasm_work_unit(wasm_spec({
            "args": ["", "--dir", "/"],
            "fuel": 5,
            "max_memory_mb": 16,
            "timeout_s": 2,
            "env": {"A": "b=c"},
            "preopen_dirs": [{"host": "in", "guest": "/in", "readonly": True}],
            "continue_on_error": True,
        }))
        self.assertEqual(parse_work_unit(json.loads(json.dumps(spec.to_dict()))), spec)

    def test_rejects_malformed_steps(self) -> None:
        grant = {"host": "a", "guest": "/a"}
        for bad in (
            {"module": ""},
            {"module": "m.cwasm"},
            {"args": "x"},
            {"args": ["a\0b"]},
            {"fuel": 0},
            {"fuel": -1},
            {"fuel": True},
            {"fuel": "9"},
            {"fuel": 2**64},
            {"max_memory_mb": 0},
            {"timeout_s": 0},
            {"env": {"A": 1}},
            {"env": {"A=B": "c"}},
            {"env": ["PATH"]},
            {"max_memory": 5},
            {"preopen_dirs": {"host": "a", "guest": "/a"}},
            {"preopen_dirs": ["a"]},
            {"preopen_dirs": [{"host": "a"}]},
            {"preopen_dirs": [{"host": "a::/", "guest": "/a"}]},
            {"preopen_dirs": [{**grant, "readonly": "yes"}]},
            {"preopen_dirs": [{**grant, "read_only": True}]},
            {"preopen_dirs": [grant, grant]},
        ):
            with self.subTest(bad), self.assertRaises(WorkUnitError):
                parse_wasm_work_unit(wasm_spec(bad))

    def test_rejects_other_runtimes_and_host_commands(self) -> None:
        host_step = {"id": "host", "kind": "exec", "cmd": ["true"]}
        for bad in (
            wasm_spec(runtime="native"),
            {**wasm_spec(), "runtime": "native", "steps": [host_step]},
            {**wasm_spec(), "steps": [host_step]},
            wasm_spec({}, host_step),
        ):
            with self.subTest(bad), self.assertRaises(WorkUnitError):
                parse_wasm_work_unit(bad)

    def test_paths_are_confined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            cwd, other = base / "work", base / "other"
            (cwd / "sub").mkdir(parents=True)
            other.mkdir()
            (cwd / "link").symlink_to(other)
            self.assertEqual(resolve_confined("sub/../sub", cwd=cwd), cwd / "sub")
            for bad in ("..", "../other", "link", str(other), "/", "../work-2"):
                with self.subTest(bad), self.assertRaises(WorkUnitError):
                    resolve_confined(bad, cwd=cwd)
            for allowed in ("../other", "link", str(other)):
                self.assertEqual(resolve_confined(allowed, cwd=cwd, allowed_roots=[other]), other)

    def test_refused_paths_and_missing_runtime_become_failed_receipts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "work"
            cwd.mkdir()
            (cwd / "m.wasm").write_bytes(b"\0asm\1\0\0\0")
            (cwd / "text.wasm").write_text("(module)")

            def run(step: dict, log_dir: Path = Path(tmp) / "logs"):
                spec = parse_wasm_work_unit(wasm_spec(step))
                return execute_wasm_work_unit(spec, cwd=cwd, log_dir=log_dir, wasmtime_bin="no-such-wasmtime").steps[0]

            outside = [{"host": "/", "guest": "/"}]
            for step, code, reason in (
                ({}, 127, "wasmtime not found"),
                ({"module": "../m.wasm"}, 126, "outside the allowed roots"),
                ({"module": "none.wasm"}, 126, "not found"),
                ({"module": "text.wasm"}, 126, "not a WebAssembly binary"),
                ({"preopen_dirs": outside}, 126, "outside the allowed roots"),
                ({"preopen_dirs": [{"host": "none", "guest": "/"}]}, 126, "not a directory"),
            ):
                with self.subTest(step):
                    receipt = run(step)
                    self.assertEqual(receipt.exit_code, code)
                    self.assertIn(reason, receipt.summary)
            receipt = run({"preopen_dirs": [{"host": ".", "guest": "/"}]}, cwd / "logs")
            self.assertIn("overlaps the log directory", receipt.summary)

    def test_policy_and_artifacts_cannot_leave_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "work"
            (cwd / "out").mkdir(parents=True)
            (Path(tmp) / "secret").write_text("secret\n")
            (cwd / "out" / "link").symlink_to("../../secret")
            for path in ("../secret", "out/link", "out"):
                with self.subTest(path):
                    spec = wasm_spec({"kind": "policy", "deny_regex": "secret", "paths": [path]})
                    receipt = execute_wasm_work_unit(parse_wasm_work_unit(spec), cwd=cwd, log_dir=tmp)
                    self.assertEqual(receipt.steps[0].exit_code, 126)
            spec = wasm_spec({"kind": "policy", "deny_regex": "x"}, artifacts=["out/link"])
            receipt = execute_wasm_work_unit(parse_wasm_work_unit(spec), cwd=cwd, log_dir=tmp)
            self.assertEqual(receipt.status, "failed")
            self.assertNotIn("sha256", receipt.artifacts[0])


class WasmCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="afowasm-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.cwd = self.base / "work"
        self.logs = self.base / "logs"
        self.cwd.mkdir()

    def build(self, wat: str, name: str = "m") -> None:
        src = self.base / f"{name}.wat"
        src.write_text(wat, encoding="utf-8")
        subprocess.run(["wat2wasm", str(src), "-o", str(self.cwd / f"{name}.wasm")], check=True)

    def run_step(self, wat: str, **step):
        """Run one module; return (its step receipt, its log)."""
        self.build(wat)
        receipt = execute_wasm_work_unit(parse_wasm_work_unit(wasm_spec(step)), cwd=self.cwd, log_dir=self.logs)
        return receipt.steps[0], (self.logs / "wu-wasm-s0.log").read_text()


@unittest.skipUnless(HAS_WASM, "wasmtime/wat2wasm not in PATH")
class TestWasmExecution(WasmCase):
    def test_hello_receipt_log_and_osc7501(self) -> None:
        self.build(print_wat("hello\nALL OK\n"))
        osc = io.StringIO()
        receipt = execute_wasm_work_unit(
            parse_wasm_work_unit(wasm_spec()),
            cwd=self.cwd, log_dir=self.logs, block_ref="block:w1", emit_osc=True, osc_stream=osc,
        )
        self.assertEqual(receipt.status, "succeeded")
        step = receipt.steps[0]
        self.assertEqual((step.summary, step.exit_code), ("ALL OK", 0))
        self.assertEqual(step.log_ref, "block:w1:s0#L1-L2")
        log = (self.logs / "wu-wasm-s0.log").read_bytes()
        self.assertEqual(log, b"hello\nALL OK\n")
        self.assertEqual(step.log_sha256, hashlib.sha256(log).hexdigest())
        self.assertIn("\x1b]7501;state=working:app=afo-wasm-worker:", osc.getvalue())
        self.assertIn("\x1b]7501;state=done:", osc.getvalue())

    def test_infinite_loop_runs_out_of_fuel(self) -> None:
        start = time.monotonic()
        step, log = self.run_step(LOOP_WAT, fuel=100_000, timeout_s=60)
        self.assertLess(time.monotonic() - start, 20)
        self.assertEqual((step.status, step.exit_code), ("failed", 134))
        self.assertEqual(step.summary, "wasm trap: all fuel consumed by WebAssembly")
        self.assertIn("backtrace", log)

    def test_trap_exit_and_timeout_are_told_apart(self) -> None:
        step, _ = self.run_step(TRAP_WAT)
        self.assertEqual(step.exit_code, 134)
        self.assertIn("unreachable", step.summary)
        # A guest can print the message of a trap, but not exit with its code.
        step, _ = self.run_step(print_wat("wasm trap: all fuel consumed\n", fd=2, exit_code=134))
        self.assertEqual(step.exit_code, 1)
        self.assertNotIn("fuel", step.summary)
        step, _ = self.run_step(print_wat("bad input\n", fd=2, exit_code=7))
        self.assertEqual((step.exit_code, step.summary), (7, "bad input"))
        step, _ = self.run_step(LOOP_WAT, fuel=2**64 - 1, timeout_s=1)
        self.assertEqual((step.exit_code, step.summary), (124, "timed out after 1s"))

    def test_memory_cap(self) -> None:
        step, _ = self.run_step(BIG_MEMORY_WAT, max_memory_mb=1)
        self.assertEqual(step.status, "failed")
        self.assertIn("exceeds memory limits", step.summary)
        self.assertEqual(self.run_step(BIG_MEMORY_WAT, max_memory_mb=8)[0].status, "passed")

    def test_output_is_bounded_and_receipt_is_jsonb_safe(self) -> None:
        with mock.patch.object(wasm_runner, "MAX_OUTPUT_BYTES", 10_000):
            step, log = self.run_step(print_wat("x" * 1000, forever=True), fuel=2**60)
        self.assertEqual(step.summary, "output exceeded 10000 bytes")
        self.assertLess(len(log), 11_000)
        step, _ = self.run_step(print_wat("a\0b\x1b[2J\n"))
        self.assertEqual(step.summary, "a b [2J")

    def test_environment_is_explicit(self) -> None:
        with mock.patch.dict(os.environ, {"HOST_SECRET": "leak"}):
            _, log = self.run_step(ENV_WAT)
            self.assertEqual(log, "")
            _, log = self.run_step(ENV_WAT, env={"GREETING": "a=b"})
        self.assertEqual(log, "GREETING=a=b\0")

    def test_filesystem_is_limited_to_granted_directories(self) -> None:
        granted = self.cwd / "granted"
        granted.mkdir()
        (granted / "ok.txt").write_text("granted data\n")
        (self.cwd / "secret.txt").write_text("secret data\n")
        (granted / "link.txt").symlink_to("../secret.txt")
        for readonly in (False, True):
            grant = [{"host": "granted", "guest": "/data", "readonly": readonly}]
            with self.subTest(readonly=readonly):
                step, _ = self.run_step(open_wat("ok.txt"), preopen_dirs=grant)
                self.assertEqual((step.status, step.summary), ("passed", "granted data"))
                for path in ("../secret.txt", "link.txt", "/secret.txt"):
                    step, log = self.run_step(open_wat(path), preopen_dirs=grant)
                    self.assertEqual(step.exit_code, 3, path)
                    self.assertNotIn("secret data", log)
        for path in ("ok.txt", "secret.txt", "granted/ok.txt"):
            self.assertEqual(self.run_step(open_wat(path))[0].exit_code, 3, path)

    def test_readonly_grant_never_changes_the_host(self) -> None:
        granted = self.cwd / "granted"
        granted.mkdir()
        grant = {"host": "granted", "guest": "/data"}
        step, _ = self.run_step(open_wat("new.txt", create=True), preopen_dirs=[{**grant, "readonly": True}])
        if os.geteuid() != 0:  # root may write to the private copy
            self.assertEqual(step.exit_code, 3)
        self.assertEqual(list(granted.iterdir()), [])
        step, _ = self.run_step(open_wat("new.txt", create=True), preopen_dirs=[grant])
        self.assertEqual(step.status, "passed")
        self.assertTrue((granted / "new.txt").is_file())

    def test_steps_stop_at_first_failure_and_policy_scans_logs(self) -> None:
        self.build(print_wat("token=abc\n"))
        policy = {"kind": "policy", "deny_regex": "token="}
        spec = parse_work_unit(wasm_spec({}, policy, {}))
        # afo-exec-block's entry point runs wasm steps in the same sandbox.
        receipt = execute_work_unit(spec, cwd=self.cwd, log_dir=self.logs)
        self.assertEqual([s.status for s in receipt.steps], ["passed", "failed"])
        self.assertNotIn("abc", receipt.steps[1].summary)

    def test_cli_run(self) -> None:
        self.build(print_wat("cli ok\n"))
        spec_path = self.base / "wu.json"
        spec_path.write_text(json.dumps(wasm_spec()))
        res = subprocess.run(
            [sys.executable, str(CLI), "run", "--spec", str(spec_path), "--cwd", str(self.cwd),
             "--log-dir", str(self.logs), "--osc7501"],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["steps"][0]["summary"], "cli ok")
        self.assertIn("\x1b]7501;", res.stderr)


@unittest.skipUnless(HAS_WASM and HAS_POSTGRES, "wasmtime/wat2wasm or PostgreSQL binaries not in PATH")
class TestWasmPostgres(WasmCase):
    """Real ephemeral PostgreSQL (Unix socket only)."""

    def setUp(self) -> None:
        super().setUp()
        # Unix socket paths are limited to about 104 bytes.
        sock = tempfile.TemporaryDirectory(prefix="afopg-")
        self.addCleanup(sock.cleanup)
        data = self.base / "pg"
        subprocess.run(
            ["initdb", "-D", str(data), "-A", "trust", "--no-locale", "-E", "UTF8"], check=True, capture_output=True
        )
        subprocess.run(
            ["pg_ctl", "-w", "-D", str(data), "-l", str(self.base / "pg.log"), "-o", f"-k {sock.name} -h ''", "start"],
            check=True, stdout=subprocess.DEVNULL,
        )
        self.addCleanup(
            subprocess.run, ["pg_ctl", "-D", str(data), "-m", "immediate", "stop"], capture_output=True
        )
        self.dsn = f"postgresql:///postgres?host={sock.name}"
        self.queue = PostgresWorkQueue(self.dsn)
        self.queue.init_schema(SCHEMA)

    def worker(self, node: str, *extra: str) -> tuple[int, dict]:
        res = subprocess.run(
            [sys.executable, str(CLI), "pg-worker", "--dsn", self.dsn, "--node", node, "--once",
             "--cwd", str(self.cwd), "--log-dir", str(self.logs), "--block-ref", "block:pg", *extra],
            capture_output=True, text=True,
        )
        self.assertTrue(res.stdout, res.stderr)
        return res.returncode, json.loads(res.stdout)

    def test_worker_claims_runs_and_commits_only_wasm(self) -> None:
        self.queue.register_node("node-wasm", capabilities=["x86_64-linux", "wasm-component"], free_ram_mb=512)
        self.queue.register_node("node-kvm", capabilities=["x86_64-linux", "nixos-microvm"], free_ram_mb=8192)
        host_step = {"id": "host", "kind": "exec", "cmd": ["true"]}
        # Older, and node-wasm has every capability it asks for: only the runtime rules it out.
        self.queue.enqueue(parse_work_unit({"work_unit_id": "wu-native", "runtime": "native", "steps": [host_step]}))
        self.build(print_wat("pg ok\n"))
        self.build(LOOP_WAT, "loop")
        caps = {"required_caps": ["wasm-component"]}
        self.queue.enqueue(parse_work_unit(wasm_spec(work_unit_id="wu-ok", **caps)))

        self.assertEqual(self.worker("node-kvm"), (0, {"status": "idle", "node_id": "node-kvm"}))
        code, out = self.worker("node-wasm")
        self.assertEqual((code, out["fencing_token"], out["committed"]), (0, 1, True))
        row = self.queue.list_work_units("wu-ok")[0]
        self.assertEqual((row["status"], row["node_id"], row["fencing_token"]), ("succeeded", "node-wasm", 1))
        self.assertEqual(row["receipt_json"], out["receipt"])
        self.assertEqual(row["receipt_json"]["steps"][0]["summary"], "pg ok")
        self.assertEqual([e["event_type"] for e in self.queue.list_events("wu-ok")], ["queued", "leased", "succeeded"])

        # Failures, and units that the sandbox will not run, are committed too.
        self.queue.enqueue(parse_work_unit(wasm_spec({"module": "loop.wasm"}, work_unit_id="wu-loop", **caps)))
        code, out = self.worker("node-wasm")
        self.assertEqual((code, out["committed"]), (1, True))
        self.assertIn("all fuel consumed", self.queue.list_work_units("wu-loop")[0]["receipt_json"]["steps"][0]["summary"])

        self.queue.enqueue(parse_work_unit({**wasm_spec(work_unit_id="wu-host", **caps), "steps": [host_step]}))
        code, out = self.worker("node-wasm")
        self.assertEqual((code, out["committed"], out["receipt"]["steps"][0]["id"]), (1, True, "admission"))

        self.assertEqual(self.worker("node-wasm")[1]["status"], "idle")
        self.assertEqual(self.queue.list_work_units("wu-native")[0]["status"], "queued")
        # Without a runtime filter, claiming works as before.
        self.assertEqual(self.queue.claim_next("node-wasm").work_unit_id, "wu-native")


if __name__ == "__main__":
    unittest.main()
