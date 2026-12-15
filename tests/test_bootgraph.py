"""BootGraph tests: parsers, cross-artifact rules, graph, fix, CLI.

Run:  python3 -m unittest discover -s tests -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from qnxbootgraph.core import (boot_graph, check_project, fix_buildfile,
                               parse_buildfile, parse_common_mk, scan_project,
                               score, script_commands)

GOOD = os.path.join(ROOT, "examples", "heartbeat")
BROKEN = os.path.join(ROOT, "examples", "broken")


def rules_for(path):
    return [f.rule for f in check_project(scan_project(path))]


def make_project(files):
    tmp = tempfile.mkdtemp()
    for rel, content in files.items():
        p = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(content)
    return tmp


BASE_BUILDFILE = """[search=${QNX_TARGET}/x86_64/bin]
[virtual=x86_64,bios] .bootstrap = {
    startup-x86
    PATH=/proc/boot procnto-smp-instr
}
[+script] .script = {
    devc-con -n9 &
    reopen /dev/con1
    app &
    [+session] esh &
}
[type=link] /usr/lib/ldqnx-64.so.2=/proc/boot/libc.so
libc.so
devc-con
esh
[perms=+r,+x] /usr/bin/app=../nto/x86_64/o/app
"""
BASE_COMMON = """ifndef QCONFIG
QCONFIG=qconfig.mk
endif
include $(QCONFIG)
NAME=app
SRCS=app.c
include $(MKFILES_ROOT)/qtargets.mk
"""
BASE_C = "#include <sys/neutrino.h>\nint main(void){int c=ChannelCreate(0);return c<0;}\n"


def base_files(**overrides):
    files = {
        "image/app.build": BASE_BUILDFILE,
        "common.mk": BASE_COMMON,
        "app.c": BASE_C,
        "nto/x86_64/o/Makefile": "include ../../common.mk\n",
    }
    files.update(overrides)
    return files


class TestExamples(unittest.TestCase):
    def test_good_example_is_clean(self):
        findings = check_project(scan_project(GOOD))
        self.assertEqual(findings, [])
        self.assertEqual(score(findings), 100)

    def test_broken_example_catches_seeded_faults(self):
        rules = rules_for(BROKEN)
        for expected in ("BG007", "BG009", "BG010", "BG012", "BG014", "BG025", "BG026"):
            self.assertIn(expected, rules)

    def test_broken_score_is_low(self):
        self.assertLess(score(check_project(scan_project(BROKEN))), 40)


class TestParsers(unittest.TestCase):
    def test_buildfile_bootstrap_and_script(self):
        bf = parse_buildfile(os.path.join(GOOD, "image", "heartbeat.build"))
        self.assertEqual(bf.virtual_cpu, "x86_64")
        self.assertTrue(bf.bootstrap[0][1].startswith("startup"))
        self.assertIn("heartbeat", bf.basenames)
        self.assertIn("ldqnx-64.so.2", bf.basenames)

    def test_script_commands_strip_session_attribute(self):
        bf = parse_buildfile(os.path.join(GOOD, "image", "heartbeat.build"))
        cmds = [c for _ln, c, _bg, _raw in script_commands(bf)]
        self.assertIn("esh", cmds)
        self.assertNotIn("[+session]", cmds)

    def test_common_mk(self):
        cm = parse_common_mk(os.path.join(GOOD, "common.mk"))
        self.assertEqual(cm.name, "heartbeat")
        self.assertEqual(cm.srcs, ["heartbeat.c"])


class TestRules(unittest.TestCase):
    def test_base_project_clean(self):
        self.assertEqual(rules_for(make_project(base_files())), [])

    def test_missing_buildfile(self):
        files = base_files()
        del files["image/app.build"]
        self.assertIn("BG001", rules_for(make_project(files)))

    def test_startup_not_first(self):
        bf = BASE_BUILDFILE.replace("startup-x86\n    PATH", "PATH")
        bf = bf.replace("procnto-smp-instr\n}", "procnto-smp-instr\n    startup-x86\n}")
        self.assertIn("BG003", rules_for(make_project(base_files(**{"image/app.build": bf}))))

    def test_script_binary_missing_from_image(self):
        bf = BASE_BUILDFILE.replace("app &\n", "ghost &\n")
        rules = rules_for(make_project(base_files(**{"image/app.build": bf})))
        self.assertIn("BG009", rules)

    def test_app_not_in_image(self):
        bf = BASE_BUILDFILE.replace("[perms=+r,+x] /usr/bin/app=../nto/x86_64/o/app\n", "")
        self.assertIn("BG010", rules_for(make_project(base_files(**{"image/app.build": bf}))))

    def test_cpu_mismatch(self):
        files = base_files()
        del files["nto/x86_64/o/Makefile"]
        files["nto/aarch64le/o/Makefile"] = "include ../../common.mk\n"
        self.assertIn("BG007", rules_for(make_project(files)))

    def test_legacy_cpu_dir(self):
        files = base_files()
        files["nto/armle-v7/o/Makefile"] = "include ../../common.mk\n"
        self.assertIn("BG021", rules_for(make_project(files)))

    def test_missing_qtargets(self):
        cm = BASE_COMMON.replace("include $(MKFILES_ROOT)/qtargets.mk\n", "")
        self.assertIn("BG019", rules_for(make_project(base_files(**{"common.mk": cm}))))

    def test_socket_needs_lib(self):
        c = "#include <sys/socket.h>\n#include <sys/neutrino.h>\n" \
            "int main(void){ChannelCreate(0);return socket(0,0,0);}\n"
        self.assertIn("BG024", rules_for(make_project(base_files(**{"app.c": c}))))

    def test_api_without_header(self):
        c = "int main(void){return ChannelCreate(0);}\n"
        self.assertIn("BG023", rules_for(make_project(base_files(**{"app.c": c}))))

    def test_foreground_driver_blocks(self):
        bf = BASE_BUILDFILE.replace("devc-con -n9 &", "devc-con -n9")
        self.assertIn("BG026", rules_for(make_project(base_files(**{"image/app.build": bf}))))


class TestGraphAndFix(unittest.TestCase):
    def test_graph_has_kernel_and_app(self):
        g = boot_graph(scan_project(GOOD))
        ids = {n["id"] for n in g["nodes"]}
        self.assertIn("procnto-smp-instr", ids)
        self.assertIn("app:heartbeat", ids)
        self.assertTrue(g["edges"])

    def test_fix_adds_linker_and_renames_legacy(self):
        proj = scan_project(BROKEN)
        fixed = fix_buildfile(proj.buildfiles[0])
        self.assertIn("ldqnx-64.so.2", fixed)
        self.assertIn("io-sock", fixed)
        self.assertNotIn("io-pkt", fixed)
        self.assertIn("PATH=/proc/boot procnto-smp-instr", fixed)


class TestCli(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "qnxbootgraph", *args],
                              cwd=ROOT, capture_output=True, text=True)

    def test_cli_good_exit_zero(self):
        r = self.run_cli("check", "examples/heartbeat")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("100/100", r.stdout)

    def test_cli_broken_exit_one(self):
        r = self.run_cli("check", "examples/broken")
        self.assertEqual(r.returncode, 1)
        self.assertIn("BG009", r.stdout)

    def test_cli_json(self):
        r = self.run_cli("check", "examples/broken", "--json")
        data = json.loads(r.stdout)
        self.assertIn("boot_graph", data)
        self.assertTrue(data["findings"])

    def test_cli_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "report.html")
            r = self.run_cli("check", "examples/broken", "--html", out)
            self.assertEqual(r.returncode, 1)
            with open(out) as fh:
                page = fh.read()
            self.assertIn("<svg", page)
            self.assertIn("BG009", page)


if __name__ == "__main__":
    unittest.main()
