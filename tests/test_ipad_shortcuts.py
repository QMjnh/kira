"""The generated iPad shortcuts: well-formed, and able to find and fetch their own updates."""

from __future__ import annotations

import importlib.util
import json
import plistlib
import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

from kira.ipad import SHORTCUT_INSTALLER, SHORTCUT_VERSIONS

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_ipad_shortcuts.py"
spec = importlib.util.spec_from_file_location("build_ipad_shortcuts", SCRIPT)
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

ADDRESS = "http://192.168.1.10:8787/api/ipad"


def values(node: object, key: str) -> list:
    """Every value stored under a key, anywhere in an action's parameters."""
    if isinstance(node, dict):
        return [value for name, value in node.items() if name == key] + [
            found for value in node.values() for found in values(value, key)
        ]
    if isinstance(node, list):
        return [found for value in node for found in values(value, key)]
    return []


def search(pattern: str, text: str) -> str:
    r"""Match like Shortcuts does. Python only knows its \z from 3.14 on."""
    found = re.search(pattern.replace(r"\z", r"\Z"), text)
    return found[0] if found else ""


class ShortcutsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with tempfile.TemporaryDirectory(prefix="kira-test-") as folder:
            builder.build(Path(folder))
            cls.workflows = {path.stem: plistlib.loads(path.read_bytes()) for path in Path(folder).iterdir()}

    def actions(self, name: str, kind: str) -> list[dict]:
        return [
            step["WFWorkflowActionParameters"]
            for step in self.workflows[name]["WFWorkflowActions"]
            if step["WFWorkflowActionIdentifier"] == f"is.workflow.actions.{kind}"
        ]

    def test_every_shortcut_has_a_version(self) -> None:
        self.assertEqual(set(self.workflows), set(SHORTCUT_VERSIONS))

    def test_actions_only_use_results_from_before_them_and_close_their_blocks(self) -> None:
        for name, workflow in self.workflows.items():
            with self.subTest(name):
                done: set[str] = set()
                blocks: list[str] = []
                for step in workflow["WFWorkflowActions"]:
                    parameters = step["WFWorkflowActionParameters"]
                    self.assertLessEqual(set(values(parameters, "OutputUUID")), done)
                    group, mode = parameters.get("GroupingIdentifier"), parameters.get("WFControlFlowMode")
                    if mode == 0:
                        self.assertNotIn(group, blocks)
                        blocks.append(group)
                    elif mode is not None:
                        self.assertEqual(blocks[-1], group)
                        if mode == 2:
                            blocks.pop()
                    if "UUID" in parameters:
                        self.assertNotIn(parameters["UUID"], done)
                        done.add(parameters["UUID"])
                self.assertEqual(blocks, [])

    def test_shortcuts_say_which_version_they_are(self) -> None:
        for name, version in SHORTCUT_VERSIONS.items():
            with self.subTest(name):
                addresses = json.dumps(self.actions(name, "downloadurl"))
                self.assertEqual(set(re.findall(r"&version=(\d+)", addresses)), {str(version)})
                if name != SHORTCUT_INSTALLER:
                    self.assertIn(f"&shortcut={quote(name, safe='')}&version={version}", addresses)

    def test_the_old_copies_are_gone_before_the_new_one_is_added(self) -> None:
        kinds = [step["WFWorkflowActionIdentifier"] for step in self.workflows[SHORTCUT_INSTALLER]["WFWorkflowActions"]]
        kinds = [kind.rsplit(".", 1)[1] for kind in kinds]
        delete, add = kinds.index("DeleteWorkflowAction"), kinds.index("openin")
        self.assertLess(max(i for i, kind in enumerate(kinds) if kind == "downloadurl"), delete)
        self.assertIn("getmyworkflows", kinds[:delete])
        self.assertIn("getmyworkflows", kinds[delete:add])
        (hand_over,) = self.actions(SHORTCUT_INSTALLER, "openin")
        self.assertEqual(hand_over["WFOpenInAppIdentifier"], "com.apple.shortcuts")
        # Everything else leaves adding to the installer, since a shortcut cannot replace itself.
        for name in set(SHORTCUT_VERSIONS) - {SHORTCUT_INSTALLER}:
            self.assertEqual(self.actions(name, "openin"), [])

    def test_numbered_copies_count_as_the_same_shortcut(self) -> None:
        find = self.actions(SHORTCUT_INSTALLER, "text.replace")[0]["WFReplaceTextFind"]
        for name in SHORTCUT_VERSIONS:
            for copy in (name, f"{name} 1", f"{name} 12", f"{name}.shortcut"):
                self.assertEqual(re.sub(find, "", copy), name)
        self.assertNotEqual(re.sub(find, "", "My Kira Cleanup"), "Kira Cleanup")
        self.assertNotEqual(re.sub(find, "", "Kira Cleanup old"), "Kira Cleanup")

    def test_only_kira_can_point_a_shortcut_at_an_update(self) -> None:
        token = "?token=" + "a" * 64
        run = "shortcuts://run-shortcut?name=Kira%20Installer&input=text&text="
        for name in SHORTCUT_VERSIONS:
            address = f"{ADDRESS}/shortcut/{quote(name, safe='')}.shortcut{token}"
            self.assertEqual(search(builder.SHORTCUT_PATTERN, address), address)
            self.assertEqual(
                search(builder.UPDATE_PATTERN, run + quote(address, safe="")), run + quote(address, safe="")
            )
        self.assertTrue(search(builder.UPDATE_PATTERN, "http://192.168.1.10:8787/#ipad"))
        for answer in (
            "Up to date",
            '{"error": "Method not allowed"}',
            "https://example.com/#ipad",
            "shortcuts://run-shortcut?name=Other&input=text&text=x",
        ):
            self.assertEqual(search(builder.UPDATE_PATTERN, answer), "")
        for address in (
            f"{ADDRESS}/receive{token}",
            f"https://example.com/api/ipad/shortcut/Kira%20Cleanup.shortcut{token}",
            f"{ADDRESS}/shortcut/../Kira%20Cleanup.shortcut{token}",
        ):
            self.assertEqual(search(builder.SHORTCUT_PATTERN, address), "")


if __name__ == "__main__":
    unittest.main()
