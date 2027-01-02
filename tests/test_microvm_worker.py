import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from afo import microvm_runner as runner
from afo.backends.postgres import LeasedWorkUnit, PostgresWorkQueue
from afo.work_units import WorkUnitError, parse_work_unit

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/afo-microvm-worker"
EXEC = {
    "id": "compile",
    "kind": "exec",
    "cmd": [
        "/bin/sh",
        "-ec",
        'test -z "${FAKE_SECRET+x}"; test "$HOME" = /work; echo changed > input; printf built > result; echo forbidden',
    ],
}
POLICY = {"kind": "policy", "id": "seal", "deny_regex": "forbidden"}
SPEC = {"work_unit_id": "build", "runtime": "nixos-microvm", "steps": [EXEC, POLICY], "artifacts": ["result"]}


class Worker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.cwd = self.base / "src"
        self.cwd.mkdir()
        (self.cwd / "input").write_text("original")
        self.logs = self.base / "logs"
        self.spec = runner.parse_microvm_work_unit(SPEC)

    def cli(self, *args):
        path = self.base / "spec.json"
        path.write_text(json.dumps(SPEC))
        return subprocess.run(
            [
                CLI,
                "run",
                "--spec",
                path,
                "--cwd",
                self.cwd,
                "--log-dir",
                self.logs,
                "--block-ref",
                "build",
                "--osc7501",
                *args,
            ],
            env={**os.environ, "FAKE_SECRET": "top-secret"},
            capture_output=True,
            text=True,
        )

    def config(self, **kw):
        spec = runner.parse_microvm_work_unit(dict(SPEC, sandbox=kw))
        return runner.sandbox_config(parse_work_unit(spec.to_dict()))

    def test_validation(self):
        with self.assertRaises(WorkUnitError):
            runner.parse_microvm_work_unit(dict(SPEC, runtime="wasm"))
        for bad in (
            dict(driver="shell"),
            dict(network="bridge"),
            dict(guest_os="bsd"),
            dict(env={"A": 1}),
            dict(ephemeral_copy=0),
            dict(ro_binds=["/"]),
            dict(driver="incus", profile="default"),
            dict(launcher="/bin/sh"),
        ):
            with self.subTest(bad=bad), self.assertRaises(WorkUnitError):
                self.config(**bad)

    def test_bwrap(self):
        config = self.config(driver="bwrap", ro_binds=["/nix/store"], env={"FOO": "bar"})
        cmd = runner.build_bwrap_command(config, self.cwd, self.spec.steps[0])
        for flag in ("--clearenv", "--unshare-all", "--unshare-net", "--new-session", "--die-with-parent"):
            self.assertIn(flag, cmd)
        self.assertIn("--ro-bind /nix/store /nix/store", " ".join(cmd))
        self.assertIn("--setenv FOO bar", " ".join(cmd))
        self.assertIn(
            "--share-net",
            runner.build_bwrap_command(self.config(network="host"), self.cwd, self.spec.steps[0]),
        )

    def test_incus_teardown(self):
        config = self.config(image="images:ubuntu/24.04", guest_os="ubuntu", vm=True, ro_binds=["/nix/store"])
        self.assertEqual(config.driver, "incus")
        commands = runner.build_incus_commands(config, self.cwd, self.spec.steps[0], "test")
        self.assertEqual(commands[0][:3], ["incus", "launch", "--ephemeral"])
        self.assertIn("--vm", commands[0])
        self.assertIn("afo-offline", commands[0])
        self.assertIn("source=/nix/store", commands[2])
        self.assertIn("readonly=true", commands[2])
        self.assertIn("-i", commands[-2])
        default_nixos = runner.build_incus_commands(
            self.config(driver="incus", guest_os="nixos"), self.cwd, self.spec.steps[0], "nix-test", node_id="quartz-microvm"
        )
        self.assertFalse(any("source=/nix/store" in cmd for cmd in default_nixos))
        self.assertIn("--config", default_nixos[0])
        self.assertIn("user.afo.node=quartz-microvm", default_nixos[0])
        with patch.object(subprocess, "run") as run:
            run.side_effect = [
                subprocess.CompletedProcess(cmd, 9 if cmd == commands[-2] else 0) for cmd in commands
            ]
            self.assertEqual(runner.run_commands(commands, None, 30), 9)
            self.assertEqual(run.call_args.args[0], ["incus", "delete", "--force", "test"])

    def test_incus_orphan_sweep_scoped_to_node(self):
        fake_list = json.dumps(
            [
                {"name": "router-backup", "config": {"user.afo.node": "quartz-microvm"}},
                {"name": "afo-untagged", "config": {}},
                {"name": "afo-other-node", "config": {"user.afo.node": "emerald-microvm"}},
                {"name": "afo-orphan-1", "config": {"user.afo.node": "quartz-microvm"}},
                {"name": "afo-orphan-2", "config": {"user.afo.node": "quartz-microvm"}},
            ]
        )
        with patch.object(subprocess, "run") as run:
            run.side_effect = [
                subprocess.CompletedProcess(["incus", "list"], 0, stdout=fake_list, stderr=""),
                subprocess.CompletedProcess(["incus", "delete"], 0, stdout="", stderr=""),
                subprocess.CompletedProcess(["incus", "delete"], 0, stdout="", stderr=""),
            ]
            swept = runner.sweep_orphaned_incus_guests("quartz-microvm")
        self.assertEqual(swept, ["afo-orphan-1", "afo-orphan-2"])
        deleted = [call.args[0] for call in run.call_args_list[1:]]
        self.assertEqual(
            deleted,
            [["incus", "delete", "--force", "afo-orphan-1"], ["incus", "delete", "--force", "afo-orphan-2"]],
        )

    def test_incus_readiness_wait_before_exec(self):
        config = self.config(driver="incus", guest_os="nixos")
        commands = runner.build_incus_commands(config, self.cwd, self.spec.steps[0], "afo-ready")
        with patch.object(subprocess, "run") as run:
            run.side_effect = [
                subprocess.CompletedProcess(commands[0], 0),  # launch
                subprocess.CompletedProcess(commands[1], 0),  # device add disk0
                subprocess.CompletedProcess(["incus", "exec"], 127),  # readiness probe 1 (not ready)
                subprocess.CompletedProcess(["incus", "exec"], 0),  # readiness probe 2 (ready!)
                subprocess.CompletedProcess(commands[2], 0),  # real step exec
                subprocess.CompletedProcess(commands[3], 0),  # delete --force
            ]
            with patch.object(runner.time, "sleep"):
                code = runner.run_commands(commands, None, 30, incus_ready_timeout=5.0)
        self.assertEqual(code, 0)
        probe = ["incus", "exec", "afo-ready", "--", "/usr/bin/env", "-i", "PATH=" + runner.BASE_ENV["PATH"], "true"]
        self.assertEqual(run.call_args_list[2].args[0], probe)
        self.assertEqual(run.call_args_list[3].args[0], probe)
        self.assertEqual(run.call_args_list[-1].args[0], ["incus", "delete", "--force", "afo-ready"])

    def test_guest_that_never_gets_ready_fails_the_step_and_is_deleted(self):
        config = self.config(driver="incus", guest_os="nixos")
        commands = runner.build_incus_commands(config, self.cwd, self.spec.steps[0], "afo-ready")
        clock = iter(range(0, 1000, 2))
        with patch.object(subprocess, "run") as run, patch.object(runner.time, "sleep"), \
                patch.object(runner.time, "monotonic", side_effect=lambda: float(next(clock))):
            run.side_effect = lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 127 if cmd[:2] == ["incus", "exec"] else 0)
            with tempfile.TemporaryFile() as out:
                code = runner.run_commands(commands, out, 300, incus_ready_timeout=10.0)
                out.seek(0)
                log = out.read().decode()
        self.assertEqual(code, runner.GUEST_NOT_READY)
        self.assertIn("not ready after 10s", log)
        sent = [c.args[0] for c in run.call_args_list]
        self.assertNotIn(commands[2], sent)  # the step itself never ran
        self.assertEqual(sent[-1], ["incus", "delete", "--force", "afo-ready"])

    def test_microvm(self):
        with patch.dict(os.environ, AFO_MICROVM_LAUNCHER="trusted-launch"):
            config = self.config(guest_os="ubuntu")
            (cmd,) = runner.commands_for(config, self.cwd, self.spec.steps[0])
            self.assertEqual(
                cmd[:7],
                ["trusted-launch", "--workspace", str(self.cwd), "--guest-os", "ubuntu", "--network", "none"],
            )
            self.assertEqual(cmd[cmd.index("--") + 1 :], EXEC["cmd"])

    def test_dry_run(self):
        p = self.cli("--driver", "bwrap", "--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--clearenv", json.loads(p.stdout)["steps"][0]["commands"][0])
        self.assertFalse(self.logs.exists())

    def test_host_policy_and_escape(self):
        def fake(commands, output, timeout):
            (cmd,) = commands
            work = Path(cmd[cmd.index("--bind") + 1])
            (work / "result").write_text("forbidden")
            (work / "escape").symlink_to(self.cwd / "input")
            return 0

        with patch.object(runner, "run_commands", fake):
            spec = runner.parse_microvm_work_unit(dict(SPEC, steps=[EXEC, dict(POLICY, paths=["result"])]))
            receipt = runner.execute_microvm_work_unit(spec, cwd=self.cwd, log_dir=self.logs, driver="bwrap")
            self.assertEqual(receipt.steps[1].status, "failed")
            spec = runner.parse_microvm_work_unit(dict(SPEC, artifacts=["escape"]))
            with self.assertRaises(WorkUnitError):
                runner.execute_microvm_work_unit(spec, cwd=self.cwd, log_dir=self.logs, driver="bwrap")

    @unittest.skipUnless(shutil.which("bwrap"), "no bwrap")
    def test_live_isolation(self):
        probe = subprocess.run(
            ["bwrap", "--unshare-all", "--ro-bind", "/", "/", "--", "/bin/sh", "-c", ":"], capture_output=True
        )
        if probe.returncode:
            self.skipTest("kernel disallows nested Bubblewrap namespaces")
        self.check_seal(self.cli("--driver", "bwrap"))

    def test_launcher_sealing(self):
        launcher = self.base / "launch"
        launcher.write_text("""#!/bin/sh
set -eu
test -z "${FAKE_SECRET+x}"
echo changed > "$2/input"
printf built > "$2/result"
echo forbidden
""")
        launcher.chmod(0o700)
        with patch.dict(os.environ, AFO_MICROVM_LAUNCHER=str(launcher)):
            self.check_seal(self.cli("--driver", "microvm"))

    def check_seal(self, p):
        self.assertEqual(p.returncode, 1, p.stderr)
        receipt = json.loads(p.stdout)
        self.assertEqual([s["status"] for s in receipt["steps"]], ["passed", "failed"])
        self.assertIn("7501", p.stderr)
        self.assertNotIn("forbidden", p.stdout)
        self.assertEqual((self.cwd / "input").read_text(), "original")
        self.assertFalse((self.cwd / "result").exists())
        self.assertEqual(receipt["diff_stat"]["files"], 2)
        self.assertEqual(receipt["artifacts"][0]["sha256"], hashlib.sha256(b"built").hexdigest())
        (log,) = self.logs.glob("*.log")
        self.assertEqual(receipt["steps"][0]["log_sha256"], hashlib.sha256(log.read_bytes()).hexdigest())
        self.assertEqual(receipt["steps"][0]["log_ref"], "build#L1-L1")

    def test_claim_and_fence_on_rejection(self):
        spec = runner.parse_microvm_work_unit(dict(SPEC, sandbox={"ephemeral_copy": False}))
        with patch("afo.backends.postgres.PostgresWorkQueue") as factory:
            queue = factory.return_value
            queue.claim_next.return_value = LeasedWorkUnit(work_unit_id="build", fencing_token=7, spec=spec)
            queue.complete.return_value = False
            main = runpy.run_path(str(CLI))["main"]
            with patch("builtins.print"):
                self.assertEqual(
                    main(
                        [
                            "pg-worker",
                            "--once",
                            "--node",
                            "node-kvm",
                            "--dsn",
                            "test",
                            "--log-dir",
                            str(self.logs),
                        ]
                    ),
                    1,
                )
            queue.claim_next.assert_called_once_with("node-kvm", lease_seconds=300, runtime="nixos-microvm")
            unit, token, receipt = queue.complete.call_args.args
            self.assertEqual((unit, token, receipt["status"]), ("build", 7, "failed"))

    @unittest.skipUnless(all(shutil.which(x) for x in ("initdb", "pg_ctl", "psql")), "no PostgreSQL")
    def test_postgres(self):
        # Unix socket paths are limited to about 104 bytes.
        sock = tempfile.TemporaryDirectory(prefix="afopg-")
        self.addCleanup(sock.cleanup)
        data = self.base / "pg"
        subprocess.run(
            ["initdb", "-D", str(data), "-A", "trust", "--no-locale", "-E", "UTF8"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "pg_ctl",
                "-w",
                "-D",
                str(data),
                "-l",
                str(self.base / "pg.log"),
                "-o",
                f"-k {sock.name} -h ''",
                "start",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        self.addCleanup(
            subprocess.run, ["pg_ctl", "-D", str(data), "-m", "immediate", "stop"], capture_output=True
        )
        self.dsn = f"postgresql:///postgres?host={sock.name}"
        self.queue = PostgresWorkQueue(self.dsn)
        self.queue.init_schema(ROOT / "sql/work_units.sql")
        for node, cap in (("node-wasm", "wasm"), ("node-kvm", "nixos-microvm")):
            self.queue.register_node(node, capabilities=[cap], free_ram_mb=4096)
        self.queue.enqueue(parse_work_unit(dict(SPEC, work_unit_id="older", runtime="wasm", steps=[EXEC])))
        self.queue.enqueue(runner.parse_microvm_work_unit(dict(SPEC, required_caps=["nixos-microvm"])))
        # Stub only the hypervisor boundary. Exercise the actual CLI and fenced SQL.
        launcher = self.base / "launcher"
        launcher.write_text('#!/bin/sh\ntest "$1" = --workspace || exit 2\nprintf built > "$2/result"\n')
        launcher.chmod(0o700)
        p = subprocess.run(
            [
                CLI,
                "pg-worker",
                "--once",
                "--dsn",
                self.dsn,
                "--node",
                "node-kvm",
                "--driver",
                "microvm",
                "--cwd",
                self.cwd,
                "--log-dir",
                self.logs,
            ],
            env={**os.environ, "AFO_MICROVM_LAUNCHER": str(launcher)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        result = json.loads(p.stdout)
        self.assertEqual((result["committed"], result["fencing_token"]), (True, 1))
        (row,) = self.queue.list_work_units("build")
        self.assertEqual((row["status"], row["node_id"], row["fencing_token"]), ("succeeded", "node-kvm", 1))
        self.assertEqual(row["receipt_json"], result["receipt"])
        self.assertEqual(row["receipt_json"]["artifacts"][0]["bytes"], 5)
        self.assertEqual(self.queue.list_work_units("older")[0]["status"], "queued")
