"""Unit tests for Ragnar's DuckyScript parser and Hak5 payload library.

    python3 -m unittest discover -s sbc/rpi-ragnar/tests -p 'test_rubber_ducky*.py' -v

Dry-run only: nothing here opens ``/dev/hidg*``, runs a payload against a host,
or talks to the Pi. ``execute_on_device`` is driven against a regular temporary
file with ``time.sleep`` patched, which is enough to assert DEFAULT_DELAY
timing (the thing that decides whether keystrokes land in the wrong order)
without a USB gadget attached.

Every parser test asserts the exact command list rather than a truthy return
value: a payload that parses but types the wrong text is worse than one that
refuses to run. The 3.0 control-flow constructs the executor does not implement
are tested as *rejections*, because silently dropping an ``IF`` would run half a
payload — the failure mode that matters most here.
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
# Two layouts: the ops repo keeps the patched module in configs/ragnar/, while a
# Ragnar checkout keeps it in python/. Both are searched so the same test file
# runs in either place.
for cand in (os.path.join(HERE, "..", "configs", "ragnar"),
             os.path.join(HERE, "..", "python"),
             os.path.join(HERE, "..")):
    if os.path.exists(os.path.join(cand, "rubber_ducky.py")):
        sys.path.insert(0, os.path.abspath(cand))
        break

import rubber_ducky as rd  # noqa: E402

MOD = rd.MODIFIERS


def parse(script):
    """Parse a dedented script; returns (parser, ok)."""
    import textwrap
    duck = rd.RubberDuckyScript()
    ok = duck.parse_ducky_format(textwrap.dedent(script).lstrip("\n"))
    return duck, ok


# ---------------------------------------------------------------------------
# DuckyScript 3.0 keywords the executor now implements
# ---------------------------------------------------------------------------

class StringLn(unittest.TestCase):
    def test_types_text_then_enter(self):
        duck, ok = parse("""
            STRINGLN cd /tmp
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [
            {"type": "string", "text": "cd /tmp"},
            {"type": "key", "key": "ENTER"},
        ])

    def test_block_types_each_line_then_enter(self):
        duck, ok = parse("""
            STRINGLN_BLOCK
            echo one
            echo two
            END_STRINGLN
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [
            {"type": "string", "text": "echo one"},
            {"type": "key", "key": "ENTER"},
            {"type": "string", "text": "echo two"},
            {"type": "key", "key": "ENTER"},
        ])

    def test_string_without_argument_is_an_error(self):
        duck, ok = parse("""
            STRING
        """)
        self.assertFalse(ok)
        self.assertIn("STRING requires text", duck.errors[0])


class DefaultDelay(unittest.TestCase):
    def test_recorded_from_both_spellings(self):
        duck, ok = parse("""
            DEFAULT_DELAY 250
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.default_delay, 250)

        duck, ok = parse("""
            DEFAULTDELAY 40
            ENTER
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.default_delay, 40)

    def test_requires_milliseconds(self):
        duck, ok = parse("""
            DEFAULT_DELAY
        """)
        self.assertFalse(ok)
        self.assertIn("DEFAULT_DELAY requires milliseconds", duck.errors[0])

    def test_timing_is_applied_after_each_command_not_after_delays(self):
        duck, ok = parse("""
            DEFAULT_DELAY 50
            DELAY 100
            ENTER
        """)
        self.assertTrue(ok, duck.errors)
        with tempfile.NamedTemporaryFile() as gadget, \
                mock.patch.object(rd.time, "sleep") as sleep:
            result = duck.execute_on_device(gadget.name, timeout=5)
            slept = [c.args[0] for c in sleep.call_args_list]
        self.assertTrue(result["success"], result)
        # The explicit 100 ms DELAY, then the default delay for ENTER only —
        # the DELAY command must not be followed by a second default pause.
        self.assertEqual(slept.count(0.1), 1)
        self.assertEqual(slept.count(0.05), 1)

    def test_no_default_delay_means_no_extra_pauses(self):
        duck, ok = parse("""
            ENTER
        """)
        self.assertTrue(ok, duck.errors)
        self.assertIsNone(duck.default_delay)
        with tempfile.NamedTemporaryFile() as gadget, \
                mock.patch.object(rd.time, "sleep") as sleep:
            duck.execute_on_device(gadget.name, timeout=5)
            slept = [c.args[0] for c in sleep.call_args_list]
        self.assertNotIn(0.05, slept)
        self.assertNotIn(0.25, slept)


class Blocks(unittest.TestCase):
    def test_rem_block_swallows_its_body_including_indented_lines(self):
        duck, ok = parse("""
            REM_BLOCK DOCUMENTATION
                STRING this must not be typed
                IF ($nope == 1)
            END_REM
            STRING real
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [{"type": "string", "text": "real"}])

    def test_unterminated_block_extends_to_end_of_file(self):
        duck, ok = parse("""
            STRING first
            REM_BLOCK
            STRING swallowed
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [{"type": "string", "text": "first"}])

    def test_extension_block_is_skipped_and_defines_do_not_leak(self):
        duck, ok = parse("""
            EXTENSION OS_DETECTION
                DEFINE #PATH inside-extension
                STRING not typed
            END_EXTENSION
            STRINGLN #PATH
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [
            {"type": "string", "text": "#PATH"},
            {"type": "key", "key": "ENTER"},
        ])


class Defines(unittest.TestCase):
    def test_both_spellings_are_expanded(self):
        duck, ok = parse("""
            DEFINE #PATH /tmp/x
            DEFINE TOKEN "secret"
            STRINGLN cd #PATH
            STRING TOKEN
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [
            {"type": "string", "text": "cd /tmp/x"},
            {"type": "key", "key": "ENTER"},
            {"type": "string", "text": "secret"},
        ])

    def test_expansion_respects_word_boundaries(self):
        duck, ok = parse("""
            DEFINE SET alpha
            STRING SETTINGS unchanged
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [{"type": "string", "text": "SETTINGS unchanged"}])

    def test_longest_name_wins(self):
        duck, ok = parse("""
            DEFINE #FULL /tmp
            DEFINE #FULL-PATH /tmp/deep
            STRING #FULL-PATH
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [{"type": "string", "text": "/tmp/deep"}])


class Keys(unittest.TestCase):
    def test_attackmode_is_a_noop_and_keystrokes_still_run(self):
        duck, ok = parse("""
            ATTACKMODE HID STORAGE
            ENTER
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [{"type": "key", "key": "ENTER"}])

    def test_hyphenated_modifier_combo(self):
        duck, ok = parse("""
            CTRL-ALT t
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [{
            "type": "key_with_modifier",
            "key": "T",
            "modifiers": MOD["CTRL"] | MOD["ALT"],
        }])

    def test_stacked_modifiers_with_space(self):
        duck, ok = parse("""
            CTRL ALT DELETE
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [{
            "type": "key_with_modifier",
            "key": "DELETE",
            "modifiers": MOD["CTRL"] | MOD["ALT"],
        }])

    def test_3_0_key_names_and_aliases(self):
        duck, ok = parse("""
            CAPSLOCK
            DOWNARROW
            ESC
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [
            {"type": "key", "key": "CAPSLOCK"},
            {"type": "key", "key": "DOWN"},
            {"type": "key", "key": "ESCAPE"},
        ])

    def test_inline_hash_inside_string_is_preserved(self):
        duck, ok = parse("""
            STRING echo #not-a-comment
        """)
        self.assertTrue(ok, duck.errors)
        self.assertEqual(duck.commands, [{"type": "string", "text": "echo #not-a-comment"}])

    def test_unknown_command_still_errors(self):
        duck, ok = parse("""
            FRABJOUS 1
        """)
        self.assertFalse(ok)
        self.assertIn("Unknown command 'FRABJOUS'", duck.errors[0])


class ControlFlowIsRejected(unittest.TestCase):
    def test_var_if_while_fail_loudly(self):
        duck, ok = parse("""
            VAR $x = 1
            IF ($x == 1)
            STRING half
            END_IF
            WHILE ($x == 1)
            END_WHILE
        """)
        self.assertFalse(ok)
        rejected = " ".join(duck.errors)
        for keyword in ("VAR", "IF", "WHILE"):
            self.assertIn(keyword, rejected)


# ---------------------------------------------------------------------------
# Hak5 library backend (synthetic tree, never the real 71 MB clone)
# ---------------------------------------------------------------------------

GOOD_PAYLOAD = "REM Title: Good Duck\nREM Description: runs\nDELAY 500\nSTRINGLN hi\n"
BAD_PAYLOAD = "REM Title: Bad Duck\nIF ($x == 1)\nSTRING half\nEND_IF\n"


class Hak5Library(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = os.path.join(self.tmp.name, "usbrubberducky-payloads")
        lib = os.path.join(root, "payloads", "library")
        good = os.path.join(lib, "recon", "GoodDuck")
        bad = os.path.join(lib, "execution", "BadDuck")
        # The real tree nests a variant one level deeper; the walk must find it
        # and the flat install name must keep it distinct from its parent.
        variant = os.path.join(lib, "credentials", "Dropbox", "Version 01")
        scripts = os.path.join(self.tmp.name, "rubber-ducky")
        for d in (good, bad, variant):
            os.makedirs(d)
        os.makedirs(scripts)
        with open(os.path.join(good, "payload.txt"), "w", encoding="utf-8") as fh:
            fh.write(GOOD_PAYLOAD)
        with open(os.path.join(bad, "payload.txt"), "w", encoding="utf-8") as fh:
            fh.write(BAD_PAYLOAD)
        with open(os.path.join(variant, "payload.txt"), "w", encoding="utf-8") as fh:
            fh.write("REM Title: Dropbox v1\nSTRINGLN variant\n")
        with open(os.path.join(bad, "helper.ps1"), "w", encoding="utf-8") as fh:
            fh.write("Write-Host hi\n")

        self.env = mock.patch.dict(os.environ, {"HAK5_DUCKY_DIR": root})
        self.dir = mock.patch.object(rd, "DEFAULT_SCRIPTS_DIR", rd.Path(scripts))
        self.env.start()
        self.dir.start()
        rd._hak5_compat_cache.clear()
        self.scripts = scripts

    def tearDown(self):
        self.dir.stop()
        self.env.stop()
        rd._hak5_compat_cache.clear()
        self.tmp.cleanup()

    def test_nested_payloads_are_found_with_category_and_compat(self):
        data = rd.list_hak5_payloads()
        self.assertTrue(data["available"])
        self.assertEqual(data["count"], 3)
        self.assertEqual(data["compatible"], 2)
        by_rel = {p["rel"]: p for p in data["payloads"]}
        self.assertEqual(set(by_rel), {
            "recon/GoodDuck", "execution/BadDuck", "credentials/Dropbox/Version 01"})
        self.assertEqual(by_rel["recon/GoodDuck"]["compat"], "ok")
        self.assertEqual(by_rel["recon/GoodDuck"]["description"], "Good Duck")
        self.assertEqual(by_rel["recon/GoodDuck"]["category"], "recon")
        self.assertEqual(by_rel["execution/BadDuck"]["compat"], "unsupported")
        self.assertIn("IF", by_rel["execution/BadDuck"]["first_error"])
        self.assertEqual(by_rel["execution/BadDuck"]["extra_files"], ["helper.ps1"])

    def test_deeper_variant_is_labelled_and_named_without_collision(self):
        by_rel = {p["rel"]: p for p in rd.list_hak5_payloads()["payloads"]}
        variant = by_rel["credentials/Dropbox/Version 01"]
        self.assertEqual(variant["category"], "credentials")
        self.assertEqual(variant["label"], "Dropbox/Version 01")
        self.assertEqual(variant["install_name"], "hak5_Dropbox_Version_01.ducky")
        installed = rd.install_hak5_payload("credentials/Dropbox/Version 01")
        self.assertTrue(installed["success"], installed)
        self.assertEqual(installed["name"], "hak5_Dropbox_Version_01.ducky")

    def test_install_prefixes_the_name_and_records_provenance(self):
        result = rd.install_hak5_payload("recon/GoodDuck")
        self.assertTrue(result["success"], result)
        self.assertEqual(result["name"], "hak5_GoodDuck.ducky")
        self.assertEqual(result["compat"], "ok")
        written = rd.Path(self.scripts, "hak5_GoodDuck.ducky").read_text(encoding="utf-8")
        self.assertTrue(written.startswith(
            "REM Installed from the Hak5 payload library: recon/GoodDuck\n"))
        self.assertIn("STRINGLN hi", written)

    def test_installed_payload_parses_with_the_executor(self):
        """The point of installing is running it: the copy must still parse."""
        rd.install_hak5_payload("recon/GoodDuck")
        duck = rd.RubberDuckyScript()
        content = rd.Path(self.scripts, "hak5_GoodDuck.ducky").read_text(encoding="utf-8")
        self.assertTrue(duck.parse_ducky_format(content), duck.errors)
        self.assertIn({"type": "string", "text": "hi"}, duck.commands)

    def test_install_prefix_never_clobbers_a_hand_written_script(self):
        mine = rd.Path(self.scripts, "GoodDuck.ducky")
        mine.write_text("REM mine\nENTER\n", encoding="utf-8")
        rd.install_hak5_payload("recon/GoodDuck")
        self.assertEqual(mine.read_text(encoding="utf-8"), "REM mine\nENTER\n")

    def test_path_traversal_is_refused(self):
        for rel in ("../../etc", "recon/../../..", "/etc", "../../../tmp"):
            result = rd.install_hak5_payload(rel)
            self.assertFalse(result["success"], rel)
            self.assertEqual(result["error"], "Invalid payload path", rel)
        self.assertEqual(os.listdir(self.scripts), [])

    def test_dot_segments_that_stay_inside_find_nothing_but_do_not_escape(self):
        """``recon/GoodDuck/../..`` resolves inside the library root, not out."""
        result = rd.install_hak5_payload("recon/GoodDuck/../..")
        self.assertFalse(result["success"])
        self.assertIn("Not in Hak5 library", result["error"])
        self.assertEqual(os.listdir(self.scripts), [])

    def test_unknown_payload_is_reported_not_raised(self):
        result = rd.install_hak5_payload("recon/NoSuchDuck")
        self.assertFalse(result["success"])
        self.assertIn("Not in Hak5 library", result["error"])

    def test_absent_clone_reports_unavailable(self):
        with mock.patch.object(rd, "_hak5_candidate_dirs",
                               lambda: [rd.Path(self.tmp.name, "nowhere")]):
            data = rd.list_hak5_payloads()
            missing = rd.install_hak5_payload("recon/GoodDuck")
        self.assertFalse(data["available"])
        self.assertEqual(data["payloads"], [])
        self.assertEqual(data["count"], 0)
        self.assertEqual(missing["error"], "Hak5 library not found")


if __name__ == "__main__":
    unittest.main()
