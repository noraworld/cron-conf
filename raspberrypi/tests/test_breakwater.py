"""Exercise the TODO observer without touching DNS, systemd, SSH or firewall rules."""

from pathlib import Path
import subprocess
import tempfile
import unittest


BIN = Path(__file__).resolve().parents[1] / "bin"
OBSERVERS = {
    "observe-crontab", "observe-cron-conf", "observe-dnsmasq-conf",
    "observe-dnsmasq-priv-conf", "observe-dnsmasq-toggle", "observe-dnsmasq-priv-toggle",
}
MOCK = r'''#!/bin/sh
case "${0##*/}" in
  restrict-all)
    case "$1 $2" in
      "check observe-discipline-conf") echo "$DISCIPLINE" ;;
      "check observe-breakwater-conf") echo "$BREAKWATER" ;;
      "check observe-chime-conf") echo "${CHIME:-1}" ;;
      check*) echo 1 ;;
      reset*) echo "$*" >> calls ;;
    esac ;;
  quotarget)
    if [ "$4" = chime ]; then echo "${CHIME_QUOTA:-$QUOTA}"; else echo "$QUOTA"; fi ;;
  sincere) echo "${SINCERE:-1}" ;;
  systemctl)
    case "$2 $3" in
      "is-active observe-firewall") echo "$GUARD" ;;
      is-active*) echo "$OBSERVE" ;;
      *) echo "$2 $3" >> calls ;;
    esac ;;
  observe-firewall)
    if [ "$1" = check ]; then echo "$FIREWALL"; else echo "$*" >> calls; fi ;;
  punish) echo punish >> calls ;;
  date) echo "$NOW" ;;
  sleep) ;;
  *) echo 1 ;;
esac
'''


class BreakwaterTests(unittest.TestCase):
    def test_startup_keeps_general_observers(self):
        script = (BIN / "search-stoppable-observer-daemons").read_text()
        script = script.rsplit('main "$@"', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("discipline", "breakwater", "unused"):
                (root / f"observe-{name}-conf.service").touch()
            setup = """
OBSERVE_FILES="./*.service"
SCHEDULER_FILE=./scheduler
systemctl() {
  if [ "$2" = stop ]; then echo "$3" >> stopped; else echo inactive; fi
}
main --skip
"""
            (root / "scheduler").symlink_to(BIN / "scheduler")
            subprocess.run(["/bin/sh"], input=script + setup, cwd=root,
                           text=True, capture_output=True, check=True)
            self.assertEqual((root / "stopped").read_text().splitlines(), ["observe-unused-conf"])

    def run_observer(self, commands):
        script = (BIN / "observe-dnsmasq-toggle-conf").read_text()
        script = script.rsplit('main "$@"', 1)[0]
        script = script.replace("/home/ubuntu/workspace/cron-conf/bin/lib/punish", "punish")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mock = root / "mock"
            mock.write_text(MOCK)
            mock.chmod(0o755)
            for name in ("restrict-all", "quotarget", "systemctl", "observe-firewall",
                         "force-vpn", "clean-repo", "cron-apply", "sincere", "punish", "sleep", "date"):
                (root / name).symlink_to(mock)
            (root / "calls").touch()
            setup = """
PATH=$PWD:/usr/bin:/bin
TIMEFRAME=qtg1400 DEBUG=0 SOURCE=. TARGET=.
export NOW=1000 DISCIPLINE=-1 BREAKWATER=-1 GUARD=inactive QUOTA=1 OBSERVE=active FIREWALL=1
"""
            result = subprocess.run(["/bin/sh"], input=script + setup + commands, cwd=root,
                                    text=True, capture_output=True, check=True)
            self.assertEqual(result.stderr, "")
            return (root / "calls").read_text().splitlines()

    def test_independent_restrictions(self):
        for discipline in (1, -1):
            for breakwater in (1, -1):
                with self.subTest(discipline=discipline, breakwater=breakwater):
                    action = "start" if discipline == 1 else "stop"
                    calls = self.run_observer(f"""
DISCIPLINE={discipline} BREAKWATER={breakwater}
OBSERVE={'inactive' if discipline == 1 else 'active'} FIREWALL={-breakwater}
todo_mode
""")
                    expected = [f"{action} {name}" for name in OBSERVERS]
                    expected.append("deny --safe" if breakwater == 1 else "allow")
                    self.assertCountEqual(calls, expected)

    def test_active_firewall_observer_prevents_release(self):
        self.assertNotIn("allow", self.run_observer("GUARD=active; todo_mode"))

    def test_release_precedes_unrelated_resets(self):
        calls = self.run_observer("""
export CHIME=-1 CHIME_QUOTA=-1
todo_mode
""")
        self.assertEqual(calls[-1], "reset observe-chime-conf")
        self.assertCountEqual(calls[:-1], ["allow", *(f"stop {name}" for name in OBSERVERS)])

    def test_relock_and_shared_penalty(self):
        calls = self.run_observer("""
OBSERVE=inactive FIREWALL=-1
todo_mode
for attempt in 1 2; do
  discipline_accomplished_last_checked_at=0
  breakwater_accomplished_last_checked_at=0
  QUOTA=-1
  todo_mode
  QUOTA=1
  todo_mode
done
""")
        for action in ("reset observe-discipline-conf", "reset observe-breakwater-conf",
                       "deny --safe", "start observe-crontab"):
            self.assertEqual(calls.count(action), 2)
        self.assertEqual(calls.count("punish"), 1)

    def test_staggered_checks_share_only_the_current_penalty(self):
        calls = self.run_observer("""
discipline_skipped=true breakwater_skipped=true
discipline_quota_refresh=true breakwater_quota_refresh=true
discipline_accomplished_last_checked_at=690
breakwater_accomplished_last_checked_at=700
QUOTA=-1
todo_mode
NOW=1010
todo_mode
QUOTA=1
todo_mode
NOW=1320 QUOTA=-1
todo_mode
""")
        self.assertEqual(calls.count("punish"), 2)

    def test_staggered_checks_only_share_penalties_for_the_same_reason(self):
        for first, second, expected in ((-1, 1, 2), (1, -1, 2), (1, 1, 1)):
            with self.subTest(first_quota=first, second_quota=second):
                calls = self.run_observer(f"""
discipline_skipped=true breakwater_skipped=true
discipline_quota_refresh=true breakwater_quota_refresh=true
discipline_accomplished_last_checked_at=690
breakwater_accomplished_last_checked_at=900
export SINCERE={-first} QUOTA={first}
check_todo discipline discipline discipline
NOW=1201 SINCERE={-second} QUOTA={second}
check_todo breakwater breakwater breakwater
test "$discipline_skipped" = false && test "$breakwater_skipped" = false
""")
                self.assertEqual(calls.count("punish"), expected)
