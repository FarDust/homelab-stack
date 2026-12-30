"""The rig against a small fake Docker: it removes what its own run labelled and touches nothing else.

Run it as `tools/opengym-testkit/README.md` says.
"""

import contextlib
import io
import unittest
from unittest import mock

import cluster
from opengym_testkit.fake_docker import KINDS, FakeDocker
from opengym_testkit.ownership import LABEL


class CleanupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.docker = FakeDocker()
        self.said = io.StringIO()
        for patch in (
            mock.patch("subprocess.run", self.docker),
            mock.patch("time.sleep"),
            contextlib.redirect_stderr(self.said),
        ):
            patch.__enter__()
            self.addCleanup(patch.__exit__, None, None, None)

    def rig(self, prefix: str = "llms") -> cluster.Rig:
        return cluster.Rig(prefix, "api:test", "web:test")

    def state(self) -> dict[str, set[str]]:
        return {kind: self.docker.names(kind) for kind in KINDS}

    def test_other_resources_with_the_same_prefix_stay(self) -> None:
        self.docker.add("container", "llms-governance_ollama")
        self.docker.add("volume", "llms-governance_ollama_data")
        self.docker.add("network", "llms-internal")
        before = self.state()
        rig = self.rig()
        rig.up()
        rig.keeper("api", "node-a", 1, "run", detach=True)
        self.assertIn("llms-api", self.docker.names("container"))
        self.assertFalse(rig.down())
        self.assertEqual(self.state(), before)
        named = [call for call in self.docker.calls if any("llms-governance" in arg for arg in call)]
        self.assertEqual(named, [])
        self.assertIn("volume llms-governance_ollama_data (no label of this test)", self.said.getvalue())

    def check_kind(self, kind: str) -> None:
        """Another resource of this kind appears during the run; only the run's own ones go."""
        rig = self.rig()
        rig.up()
        own = self.docker.names(kind)
        self.assertTrue(own)
        self.docker.add(kind, "llms-other")
        self.docker.add(kind, "llms-older-run", {LABEL: "llms.0000"})
        rig.down()
        self.assertEqual(self.docker.names(kind), {"llms-other", "llms-older-run"})

    def test_containers_are_removed_by_label(self) -> None:
        self.check_kind("container")

    def test_networks_are_removed_by_label(self) -> None:
        self.check_kind("network")
        rig = self.rig("other")
        rig.up()
        self.docker.items["network"].pop("other")
        self.docker.add("network", "other")  # somebody else took the name during the run
        rig.down()
        self.assertIn("other", self.docker.names("network"))

    def test_volumes_are_removed_by_label(self) -> None:
        self.check_kind("volume")

    def test_everything_created_has_the_label(self) -> None:
        rig = self.rig()
        rig.up()
        for volume in ("node-a", "node-b"):
            rig.keeper("job", volume, 1, "init")
        rig.bootstrap_bucket()
        rig.keeper("api", "node-a", 1, "run", detach=True)
        for call in self.docker.calls:
            if call[0] in ("run", "create") or call[1] == "create":
                self.assertIn("--label", call, call[:4])
        key, value = rig.owned.label.split("=", 1)
        self.assertTrue(value.startswith("llms."))
        self.assertNotEqual(rig.owned.label, self.rig().owned.label)
        for kind in KINDS:
            for name, item in self.docker.items[kind].items():
                if not name.startswith("unnamed-"):
                    self.assertEqual(item["labels"], {key: value}, name)

    def test_unnamed_volumes_go_with_their_container(self) -> None:
        self.docker.add("volume", "unnamed-other")
        rig = self.rig()
        rig.up()
        rig.keeper("refused", "node-a", 1, "run", detach=True)
        rig.remove("refused")
        rig.down()
        self.assertEqual(self.docker.names("volume"), {"unnamed-other"})

    def test_a_taken_name_stops_the_test_before_it_creates_anything(self) -> None:
        taken = [("network", "llms")]
        taken += [("container", f"llms-{part}") for part in ("rustfs", "keycloak", "web", "api", "job", "refused")]
        taken += [("volume", f"llms-{part}") for part in ("secrets", "rustfs", "node-a", "node-b")]
        for kind, name in taken:
            with self.subTest(kind=kind, name=name):
                self.docker.__init__()
                self.docker.add(kind, name)
                before = self.state()
                rig = self.rig()
                with self.assertRaisesRegex(RuntimeError, f"{kind} {name} .no label of this test"):
                    rig.up()
                self.assertEqual(rig.logs("web"), "")
                rig.down()
                self.assertEqual(self.docker.changes, 0)
                self.assertEqual(self.state(), before)

    def test_leftovers_of_another_run_are_named_and_stay(self) -> None:
        first = self.rig()
        first.up()
        before = self.state()
        second = self.rig()
        with self.assertRaisesRegex(RuntimeError, "from run llms"):
            second.up()
        second.down()
        self.assertEqual(self.state(), before)

    def test_a_volume_that_appears_after_the_check_is_not_adopted(self) -> None:
        rig = self.rig()
        with mock.patch.object(rig.owned, "require_free_names"):
            self.docker.add("volume", "llms-rustfs")
            with self.assertRaisesRegex(RuntimeError, "llms-rustfs already existed"):
                rig.up()
        rig.down()
        self.assertEqual(self.state(), {"container": set(), "network": set(), "volume": {"llms-rustfs"}})

    def test_down_twice(self) -> None:
        rig = self.rig()
        rig.up()
        rig.down()
        changes = self.docker.changes
        self.docker.add("container", "llms-web")
        self.docker.add("volume", "llms-rustfs")
        self.docker.add("network", "llms")
        before = self.state()
        self.assertFalse(rig.down())
        self.assertEqual(self.docker.changes, changes)
        self.assertEqual(self.state(), before)

    def test_an_interrupted_up_is_cleaned_at_every_step(self) -> None:
        self.rig().up()
        steps = self.docker.changes
        self.assertGreater(steps, 5)
        for step in range(1, steps + 1):
            for moment in ("before", "after"):
                with self.subTest(step=step, moment=moment):
                    self.docker.__init__()
                    self.docker.add("container", "llms-governance_ollama")
                    self.docker.add("volume", "llms-governance_ollama_data")
                    before = self.state()
                    self.docker.interrupt = (step, moment)
                    rig = self.rig()
                    with self.assertRaises(KeyboardInterrupt):
                        rig.up()
                    self.assertFalse(rig.down())
                    self.assertEqual(self.state(), before)

    def test_what_could_not_be_removed_is_reported(self) -> None:
        rig = self.rig()
        rig.up()
        self.docker.stuck = {"llms-rustfs"}
        self.assertIn("volume llms-rustfs", rig.down())
        self.docker.stuck = set()
        self.docker.broken = "volume ls"
        self.assertRegex(" ".join(rig.down()), "volume: .*does not answer")

    def test_the_keeper_uses_only_names_that_up_checked(self) -> None:
        rig = self.rig()
        rig.up()
        for name, volume in (("extra", "node-a"), ("api", "node-c")):
            with self.assertRaises(ValueError):
                rig.keeper(name, volume, 1, "run")


if __name__ == "__main__":
    unittest.main()
