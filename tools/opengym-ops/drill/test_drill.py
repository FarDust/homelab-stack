"""The drill against a fake Docker: it removes what its own run labelled and touches nothing else.

Run it as `tools/opengym-testkit/README.md` says.
"""

import contextlib
import io
import unittest
from pathlib import Path
from unittest import mock

import run
from opengym_testkit.fake_docker import KINDS, FakeDocker
from opengym_testkit.ownership import LABEL


class DrillCleanupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.docker = FakeDocker()
        self.docker.on_exec = self.answer
        self.said = io.StringIO()
        for patch in (
            mock.patch("subprocess.run", lambda *args, **options: self.docker(*args, **options)),
            mock.patch("subprocess.Popen", return_value=mock.Mock(**{"wait.return_value": 0})),
            mock.patch("time.sleep"),
            contextlib.redirect_stderr(self.said),
            contextlib.redirect_stdout(self.said),
        ):
            patch.__enter__()
            self.addCleanup(patch.__exit__, None, None, None)

    @staticmethod
    def answer(args: list[str]) -> str:
        return "llms-m Running" if args[3:5] == ["service", "ps"] else "ok"

    def drill(self) -> run.Drill:
        return run.Drill("llms", "keeper:test", Path("cluster-utils"))

    def fresh(self) -> None:
        self.docker = FakeDocker()
        self.docker.on_exec = self.answer

    def state(self) -> dict[str, set[str]]:
        return {kind: self.docker.names(kind) for kind in KINDS}

    def test_other_resources_with_the_same_prefix_stay(self) -> None:
        self.docker.add("container", "llms-governance_ollama")
        self.docker.add("volume", "llms-governance_ollama_data")
        before = self.state()
        drill = self.drill()
        drill.up()
        self.assertEqual(self.docker.names("container"), {"llms-governance_ollama", "llms-m", "llms-w", "llms-ops"})
        self.assertFalse(drill.down())
        self.assertEqual(self.state(), before)
        self.assertIn("volume llms-governance_ollama_data (no label of this test)", self.said.getvalue())

    def test_everything_created_has_the_label(self) -> None:
        self.drill().up()
        for kind in KINDS:
            for name, item in self.docker.items[kind].items():
                if not name.startswith("unnamed-"):
                    self.assertRegex(item["labels"].get(LABEL, ""), r"^llms\.[0-9a-f]{16}$", name)

    def test_a_taken_name_stops_the_drill_before_it_creates_anything(self) -> None:
        for kind, name in (
            ("network", "llms"),
            ("container", "llms-m"),
            ("container", "llms-w"),
            ("container", "llms-ops"),
        ):
            with self.subTest(kind=kind, name=name):
                self.fresh()
                self.docker.add(kind, name)
                before = self.state()
                with self.assertRaises(run.typer.Exit):
                    run.main("keeper:test", Path("cluster-utils"), "llms")
                self.assertEqual(self.docker.changes, 0)  # `docker exec` counts as a change too
                self.assertEqual(self.state(), before)
                self.assertIn(f"{kind} {name} (no label of this test)", self.said.getvalue())

    def test_names_taken_by_others_after_the_run_stay(self) -> None:
        drill = self.drill()
        drill.up()
        drill.down()
        changes = self.docker.changes
        self.docker.add("network", "llms")
        self.docker.add("container", "llms-m")
        before = self.state()
        self.assertFalse(drill.down())
        self.assertEqual(self.docker.changes, changes)
        self.assertEqual(self.state(), before)

    def test_an_interrupted_up_is_cleaned_at_every_step(self) -> None:
        self.drill().up()
        steps = self.docker.changes
        self.assertGreater(steps, 5)
        for step in range(1, steps + 1):
            for moment in ("before", "after"):
                with self.subTest(step=step, moment=moment):
                    self.fresh()
                    self.docker.add("container", "llms-governance_ollama")
                    self.docker.add("volume", "llms-governance_ollama_data")
                    before = self.state()
                    self.docker.interrupt = (step, moment)
                    drill = self.drill()
                    with self.assertRaises(KeyboardInterrupt):
                        drill.up()
                    self.assertFalse(drill.down())
                    self.assertEqual(self.state(), before)

    def test_what_could_not_be_removed_is_reported(self) -> None:
        drill = self.drill()
        drill.up()
        self.docker.stuck = {"llms-w"}
        self.assertRegex(" ".join(drill.down()), "container ")


if __name__ == "__main__":
    unittest.main()
