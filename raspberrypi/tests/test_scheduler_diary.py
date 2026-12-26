"""Check scheduled diary commands with mocked runners, without dispatching Actions."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


RASPBERRYPI = Path(__file__).resolve().parents[1]
TIMEOUT_MOCK = r'''#!/bin/sh
[ "$1 $2 $3 $4" = "-k 10 120 todo-auto-check" ] || exit 125
shift 3
exec "$@"
'''
CHECK_MOCK = r'''#!/bin/sh
case "$2" in
  noraworld/daily-report) workflow=batch-work.yml ;;
  *) workflow=batch.yml ;;
esac
printf '%s\n' "$*" >> "$MOCK_ROOT/$workflow.checks"
if [ "$2" = "noraworld/reserved-diary" ]; then
  exit "$CHECK_STATUS"
fi
'''
RUNNER_MOCK = r'''
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
assert args[:3] == ["--repo", "noraworld/diary-templates-assistant", "--workflow"]
assert len(args) == 4
workflow = args[3]
assert workflow in ("batch.yml", "batch-work.yml")
root = Path(os.environ["MOCK_ROOT"])
repos = ["reserved-diary", "private-diary"] if workflow == "batch.yml" else ["daily-report"]
expected = []
for repo in repos:
    template = "diary-templates" if repo == "reserved-diary" else repo + "-templates"
    expected.append(f"--main-repo noraworld/{repo} --template-repo noraworld/{template} --update-cache --quiet --force")
assert (root / (workflow + ".checks")).read_text().splitlines() == expected
(root / (workflow + ".started")).write_text(json.dumps(args))
peer = "batch-work.yml" if workflow == "batch.yml" else "batch.yml"
deadline = time.monotonic() + 5
while not (root / (peer + ".started")).exists():
    if time.monotonic() >= deadline:
        sys.exit("The other workflow was not started while this one was running")
    time.sleep(0.02)
sys.exit(1 if os.environ["FAILED_WORKFLOW"] == workflow else 0)
'''


def mock_commands(root):
    scripts = {
        "flock": f"""#!{sys.executable}
import fcntl, sys
assert sys.argv[1:] == ["-n", "-E", "75", "8"]
try:
    fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(75)
""",
        "sleep": "#!/bin/sh\nexit 0",
        "date": """#!/bin/sh
[ "$TZ" = Asia/Tokyo ] && [ "$1" = +%F ] || exit 1
echo 2026-12-26
""",
        "ghc": """#!/bin/sh
echo "$*" >> "$MOCK_ROOT/api"
case "$1" in
  api)
    [ "$HISTORY" != error ] || exit 1
    echo "$HISTORY" ;;
  issue)
    if [ "$4" = "$UPDATED" ]; then
      echo '[{"title":"2026-12-26"}]'
    else
      echo '[{"title":"2026-12-25"}]'
    fi ;;
  *) exit 1 ;;
esac
""",
        "timeout": TIMEOUT_MOCK,
        "todo-auto-check": CHECK_MOCK,
        "gwr": '#!/bin/sh\necho "$*" >> "$MOCK_ROOT/runs"',
    }
    for name, script in scripts.items():
        (root / name).write_text(script)
        (root / name).chmod(0o755)
    (root / "jq").symlink_to(shutil.which("jq"))
    return dict(os.environ, PATH=f"{root}:/usr/bin:/bin", HOME=str(root), MOCK_ROOT=str(root),
                HISTORY='{"total_count":0,"workflow_runs":[]}', UPDATED="", CHECK_STATUS="0")


class BatchGuardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = mock_commands(self.root)

    def invoke(self, *args, status=0):
        result = subprocess.run(["/bin/sh", str(RASPBERRYPI / "bin" / "scheduler"), *args],
                                env=self.env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, status, result.stderr)
        return result.stderr

    def history(self, *states):
        runs = [dict(status=s, conclusion=c) for s, c in states]
        self.env["HISTORY"] = json.dumps(dict(total_count=len(runs), workflow_runs=runs))

    def assert_no_changes(self):
        self.assertFalse(list(self.root.glob("*.checks")))
        self.assertFalse((self.root / "runs").exists())

    def test_early_diary_then_both_cron_commands(self):
        self.invoke("diary-batch")
        self.history(("completed", "success"))
        self.invoke("diary-batch")
        self.history()
        self.invoke("work-batch")
        runs = (self.root / "runs").read_text().splitlines()
        self.assertEqual([line.split()[-1] for line in runs], ["batch.yml", "batch-work.yml"])
        self.assertEqual(len((self.root / "batch.yml.checks").read_text().splitlines()), 2)

    def test_skip_before_checks(self):
        for state in ("queued", "in_progress", "waiting", "completed"):
            self.history(("completed", "failure"), (state, "success" if state == "completed" else None))
            self.invoke("diary-batch")
            self.assert_no_changes()
        api = (self.root / "api").read_text()
        self.assertIn("batch.yml/runs?branch=main&event=workflow_dispatch&created=%3E%3D2026-12-26T00:00:00%2B09:00", api)
        self.assertNotIn("issue list", api)

    def test_partial_failure(self):
        self.history(("completed", "failure"))
        for repo in ("reserved-diary", "private-diary"):
            self.env["UPDATED"] = "noraworld/" + repo
            self.assertIn(repo, self.invoke("diary-batch", status=1))
            self.assert_no_changes()

    def test_cancelled_before_update(self):
        self.history(("completed", "cancelled"))
        self.invoke("work-batch")
        self.assertIn("noraworld/daily-report", (self.root / "api").read_text())
        self.assertIn("batch-work.yml", (self.root / "runs").read_text())

    def test_history_error(self):
        for response in ("error", '{"total_count":1,"workflow_runs":[]}',
                         '{"total_count":1,"workflow_runs":[{"status":"completed"}]}'):
            self.env["HISTORY"] = response
            self.invoke("diary-batch", status=1)
            api = self.root / "api"
            self.assertEqual(len(api.read_text().splitlines()), 3)
            api.unlink()
            self.assert_no_changes()

    def test_force_respects_lock(self):
        import fcntl
        locks = self.root / ".cache" / "scheduler"
        locks.mkdir(parents=True)
        with (locks / "diary-batch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.invoke("diary-batch", "--force")
            self.assert_no_changes()
            self.invoke("work-batch", "--force")
        self.invoke("diary-batch", "--force")
        self.assertFalse((self.root / "api").exists())
        self.assertEqual(len((self.root / "runs").read_text().splitlines()), 2)


class SchedulerDiaryTest(unittest.TestCase):
    def test_cron_commands_run_independently_and_preserve_exit_status(self):
        entries = []
        for line in (RASPBERRYPI / "schedules.cron").read_text().splitlines():
            fields = line.split()
            if fields[5:7] in (["scheduler", "diary-batch"], ["scheduler", "work-batch"]):
                self.assertEqual(fields[:5], ["35", "7", "*", "*", "*"])
                self.assertEqual(len(fields), 7)
                entries.append(fields[6])
        self.assertCountEqual(entries, ["diary-batch", "work-batch"])

        for failed_workflow, check_status in (("", 0), ("batch.yml", 0), ("batch-work.yml", 0), ("", 1), ("", 124)):
            with self.subTest(workflow=failed_workflow, check=check_status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                env = mock_commands(root)
                runner = root / "gwr"
                runner.write_text(f"#!{sys.executable}\n" + RUNNER_MOCK)
                runner.chmod(0o755)
                garnish = root / "garnish"
                garnish.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$MOCK_ROOT/garnish-calls"\n')
                garnish.chmod(0o755)
                env.update(FAILED_WORKFLOW=failed_workflow, CHECK_STATUS=str(check_status))
                processes = []
                try:
                    for service in entries:
                        process = subprocess.Popen(
                            ["/bin/sh", str(RASPBERRYPI / "bin" / "scheduler"), service],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                        processes.append((service, process))
                    for service, process in processes:
                        _, stderr = process.communicate(timeout=10)
                        workflow = "batch.yml" if service == "diary-batch" else "batch-work.yml"
                        self.assertEqual(process.returncode, int(failed_workflow == workflow), stderr)
                        if service == "diary-batch" and check_status:
                            self.assertIn("noraworld/reserved-diary", stderr)
                    self.assertFalse((root / "garnish-calls").exists())
                    subprocess.run(["/bin/sh", str(RASPBERRYPI / "bin" / "scheduler"), "good"],
                                   env=env, check=True)
                    self.assertEqual((root / "garnish-calls").read_text(), "wipe --force\n")
                finally:
                    for _, process in processes:
                        if process.poll() is None:
                            process.kill()
                            process.communicate()


if __name__ == "__main__":
    unittest.main()
