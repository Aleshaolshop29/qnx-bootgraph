"""BootGraph core: parsers and cross-artifact consistency rules for QNX 8.0 projects.

A QNX system image is assembled from several artifacts that must agree with
each other, but no single QNX tool checks that agreement before you boot:

* ``common.mk``           - what the recursive-make build produces (NAME, SRCS, LIBS)
* ``nto/<cpu>/<variant>`` - which CPU/variant combinations actually get built
* ``*.build``             - the mkifs buildfile: bootstrap, boot script, image contents
* C/C++ sources           - which QNX APIs (and therefore headers/libraries) are used

BootGraph parses all four, builds the boot graph (bootloader -> startup ->
procnto -> boot script -> services -> your application) and reports every
place where the artifacts disagree: an application that is built but never
put in the image, a boot script that launches a binary the image does not
contain, a buildfile for x86_64 wrapped around aarch64le variant dirs, a
missing ``ldqnx-64.so.2`` runtime-linker link, QNX 7.x leftovers that QNX 8.0
removed, and so on.  It runs on the host with no QNX licence and no target.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# QNX 8.0 facts (each tied to the official SDP 8.0 documentation)
# --------------------------------------------------------------------------
DOC_MKIFS = "https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/m/mkifs.html"
DOC_COMMON = "https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.prog/topic/make_convent_COMMONMAN.html"
DOC_SINGLE = "https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.prog/topic/make_convent_Single_application.html"

CPUS_80 = {"x86_64", "aarch64le"}                 # only 64-bit CPUs in SDP 8.0
CPUS_LEGACY = {"x86", "armle-v7", "armle", "ppcbe", "mipsle", "shle"}
QCC_TARGETS = {"x86_64": "gcc_ntox86_64", "aarch64le": "gcc_ntoaarch64le"}
VARIANTS = {"o", "g", "o.be", "g.be", "o.le", "g.le", "o-g", "o-pie", "g-pie"}
KERNEL = "procnto-smp-instr"                      # SDP 8.0 kernel image name
RUNTIME_LINKER = "ldqnx-64.so.2"
# Commands the kernel itself interprets in a [+script] block; they are not
# files in the image, so they must never be reported as "missing binaries".
SCRIPT_BUILTINS = {
    "display_msg", "reopen", "waitfor", "procmgr_symlink", "procmgr_daemon",
    "mount", "ln", "echo", "cd", "setconf", "getconf", "export", "umask",
    "path", "libpath", "seedres", "random", "dumper", "slog2", "hostname",
}
# QNX 7.x components removed/renamed in 8.0 -> replacement
REMOVED_80 = {
    "io-pkt": "io-sock", "io-pkt-v4": "io-sock", "io-pkt-v6-hc": "io-sock",
    "slogger": "slogger2", "devc-pty": "devc-pty (check SDP 8.0 driver list)",
    "ldqnx.so.2": RUNTIME_LINKER, "procnto": KERNEL,
}
# QNX-specific APIs -> (header that must be included, extra LIBS entry or None)
QNX_APIS = {
    "ChannelCreate": ("sys/neutrino.h", None),
    "ChannelDestroy": ("sys/neutrino.h", None),
    "ConnectAttach": ("sys/neutrino.h", None),
    "MsgSend": ("sys/neutrino.h", None),
    "MsgReceive": ("sys/neutrino.h", None),
    "MsgReceivePulse": ("sys/neutrino.h", None),
    "MsgReply": ("sys/neutrino.h", None),
    "MsgDeliverEvent": ("sys/neutrino.h", None),
    "InterruptAttach": ("sys/neutrino.h", None),
    "InterruptAttachEvent": ("sys/neutrino.h", None),
    "ThreadCtl": ("sys/neutrino.h", None),
    "TimerCreate": ("time.h", None),
    "ClockCycles": ("sys/neutrino.h", None),
    "slog2c": ("sys/slog2.h", None),
    "slog2_register": ("sys/slog2.h", None),
    "resmgr_attach": ("sys/iofunc.h", None),
    "iofunc_attr_init": ("sys/iofunc.h", None),
    "name_attach": ("sys/dispatch.h", None),
    "dispatch_create": ("sys/dispatch.h", None),
    "mmap_device_io": ("sys/mman.h", None),
    "mmap_device_memory": ("sys/mman.h", None),
    "in32": ("hw/inout.h", None),
    "out32": ("hw/inout.h", None),
    "socket": ("sys/socket.h", "socket"),
    "getaddrinfo": ("netdb.h", "socket"),
}


@dataclass
class Finding:
    rule: str
    severity: str            # error | warning | info
    title: str
    detail: str
    where: str = ""
    fix: str = ""

    def as_dict(self):
        return vars(self).copy()


@dataclass
class Entry:
    target: str
    host: str
    attrs: dict
    line: int
    raw: str


@dataclass
class Buildfile:
    path: str
    entries: list = field(default_factory=list)       # list[Entry]
    bootstrap: list = field(default_factory=list)     # list[(lineno, text)]
    script: list = field(default_factory=list)        # list[(lineno, text)]
    search_paths: list = field(default_factory=list)
    virtual_cpu: str = ""
    boot_method: str = ""
    has_script_block: bool = False
    has_bootstrap_block: bool = False
    lines: list = field(default_factory=list)

    @property
    def targets(self):
        return {e.target for e in self.entries}

    @property
    def basenames(self):
        return {os.path.basename(t) for t in self.targets if t}


@dataclass
class CommonMk:
    path: str
    name: str = ""
    srcs: list = field(default_factory=list)
    libs: list = field(default_factory=list)
    installdir: str = ""
    includes: list = field(default_factory=list)
    raw: str = ""


@dataclass
class Project:
    root: str
    buildfiles: list = field(default_factory=list)
    common_mks: list = field(default_factory=list)
    sources: list = field(default_factory=list)       # list[(path, text)]
    variant_cpus: set = field(default_factory=set)
    variant_dirs: list = field(default_factory=list)  # list[(cpu, variant, path)]
    cpu_dirs_without_variant: list = field(default_factory=list)


# --------------------------------------------------------------------------
# Parsers
# --------------------------------------------------------------------------
_ATTR_RE = re.compile(r"^\s*\[([^\]]*)\]\s*(.*)$")


def _strip_comment(line: str) -> str:
    # In a buildfile, '#' starts a comment when preceded by whitespace.
    m = re.search(r"(^|\s)#", line)
    return line[: m.start()] if m else line


def _parse_attrs(text: str) -> dict:
    attrs = {}
    for tok in text.split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            attrs[k.strip().lstrip("+-")] = v.strip()
        else:
            attrs[tok.strip().lstrip("+-")] = True
    return attrs


def parse_buildfile(path: str) -> Buildfile:
    bf = Buildfile(path=path)
    with open(path, encoding="utf-8", errors="replace") as fh:
        bf.lines = fh.read().splitlines()
    block = None            # None | 'bootstrap' | 'script' | 'other'
    pending_attrs = {}
    for i, raw in enumerate(bf.lines, 1):
        line = _strip_comment(raw).strip()
        if not line:
            continue
        if block:
            if line.startswith("}"):
                block = None
                continue
            if block == "bootstrap":
                bf.bootstrap.append((i, line))
            elif block == "script":
                bf.script.append((i, line))
            continue
        attrs = {}
        m = _ATTR_RE.match(line)
        if m:
            attrs = _parse_attrs(m.group(1))
            line = m.group(2).strip()
            if "search" in attrs:
                bf.search_paths += [p for p in str(attrs["search"]).split(":") if p]
            if "virtual" in attrs:
                parts = str(attrs["virtual"]).split(",")
                bf.virtual_cpu = parts[0]
                bf.boot_method = parts[1] if len(parts) > 1 else ""
            if not line:
                pending_attrs = attrs
                continue
        attrs = {**pending_attrs, **attrs}
        pending_attrs = {}
        # block opening:  name = {   or   name={
        bm = re.match(r"^([^\s=]+)\s*=\s*\{\s*$", line)
        if bm:
            name = bm.group(1)
            if "virtual" in attrs or "physical" in attrs or name in (".bootstrap", "boot"):
                block = "bootstrap"
                bf.has_bootstrap_block = True
            elif "script" in attrs or name in (".script", "init"):
                block = "script"
                bf.has_script_block = True
            else:
                block = "other"
                bf.entries.append(Entry(name, "{...}", attrs, i, raw.strip()))
            continue
        if "=" in line:
            target, host = [s.strip() for s in line.split("=", 1)]
            bf.entries.append(Entry(target, host, attrs, i, raw.strip()))
        elif line:
            bf.entries.append(Entry(line, line, attrs, i, raw.strip()))
    return bf


def parse_common_mk(path: str) -> CommonMk:
    cm = CommonMk(path=path)
    with open(path, encoding="utf-8", errors="replace") as fh:
        cm.raw = fh.read()
    for raw in cm.raw.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line.startswith("include"):
            cm.includes.append(line[len("include"):].strip())
            continue
        m = re.match(r"^(NAME|SRCS|LIBS|INSTALLDIR)\s*(\+?=)\s*(.*)$", line)
        if m:
            key, _op, val = m.groups()
            vals = val.split()
            if key == "NAME":
                cm.name = vals[0] if vals else ""
            elif key == "SRCS":
                cm.srcs += vals
            elif key == "LIBS":
                cm.libs += vals
            elif key == "INSTALLDIR":
                cm.installdir = vals[0] if vals else ""
    return cm


def scan_project(root: str) -> Project:
    proj = Project(root=root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
        rel = os.path.relpath(dirpath, root)
        parts = [] if rel == "." else rel.split(os.sep)
        if len(parts) >= 2 and parts[-2] == "nto":
            cpu = parts[-1]
            sub = [d for d in dirnames]
            if not any(s in VARIANTS for s in sub):
                proj.cpu_dirs_without_variant.append((cpu, dirpath))
        if len(parts) >= 3 and parts[-3] == "nto":
            cpu, variant = parts[-2], parts[-1]
            proj.variant_cpus.add(cpu)
            proj.variant_dirs.append((cpu, variant, dirpath))
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            if fn.endswith(".build") or fn.endswith(".bld"):
                proj.buildfiles.append(parse_buildfile(p))
            elif fn == "common.mk":
                proj.common_mks.append(parse_common_mk(p))
            elif fn.endswith((".c", ".cc", ".cpp", ".h", ".hpp")):
                with open(p, encoding="utf-8", errors="replace") as fh:
                    proj.sources.append((p, fh.read()))
    return proj


def script_commands(bf: Buildfile):
    """Yield (lineno, command_basename, background, raw) for boot-script lines."""
    for lineno, text in bf.script:
        t = text.strip()
        if not t or t.startswith("#"):
            continue
        background = t.rstrip().endswith("&")
        t = re.sub(r"^\[[^\]]*\]\s*", "", t)          # [+session] esh &
        tokens = [tok for tok in t.rstrip("&").split() if "=" not in tok.split("/")[0] or tok.startswith("/")]
        tokens = [tok for tok in tokens if not re.match(r"^[A-Z_][A-Z0-9_]*=", tok)]
        if not tokens:
            continue
        yield lineno, os.path.basename(tokens[0]), background, text


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------
RULES = {
    "BG001": ("error", "No mkifs buildfile in project", DOC_MKIFS),
    "BG002": ("error", "Buildfile has no bootstrap block", DOC_MKIFS),
    "BG003": ("error", "Startup program is not the first bootstrap executable", DOC_MKIFS),
    "BG004": ("error", "Kernel (procnto) missing or not last in bootstrap", DOC_MKIFS),
    "BG005": ("warning", "Plain 'procnto' instead of SDP 8.0 'procnto-smp-instr'", DOC_MKIFS),
    "BG006": ("error", "Buildfile CPU is not a QNX 8.0 CPU", DOC_MKIFS),
    "BG007": ("error", "Buildfile CPU disagrees with built variant CPUs", DOC_COMMON),
    "BG008": ("warning", "No [+script] boot script block", DOC_MKIFS),
    "BG009": ("error", "Boot script launches a binary that is not in the image", DOC_MKIFS),
    "BG010": ("error", "Application built by common.mk is not in the image", DOC_COMMON),
    "BG011": ("warning", "Application is in the image but never started", DOC_MKIFS),
    "BG012": ("error", "Missing ldqnx-64.so.2 runtime-linker link", DOC_MKIFS),
    "BG013": ("warning", "No libc.so in the image", DOC_MKIFS),
    "BG014": ("error", "Duplicate target path in image", DOC_MKIFS),
    "BG015": ("warning", "Host path in buildfile does not exist", DOC_MKIFS),
    "BG016": ("error", "Executable in image without +x permission", DOC_MKIFS),
    "BG017": ("warning", "PATH=/proc/boot not set for the kernel", DOC_MKIFS),
    "BG018": ("error", "common.mk does not include qconfig.mk", DOC_COMMON),
    "BG019": ("error", "common.mk does not include qtargets.mk", DOC_COMMON),
    "BG020": ("error", "SRCS file listed in common.mk does not exist", DOC_COMMON),
    "BG021": ("error", "Legacy 32-bit CPU directory (removed in QNX 8.0)", DOC_SINGLE),
    "BG022": ("warning", "CPU directory without a variant (o/g) directory", DOC_SINGLE),
    "BG023": ("warning", "QNX API used without its header", DOC_SINGLE),
    "BG024": ("warning", "API needs a library that LIBS does not list", DOC_COMMON),
    "BG025": ("error", "QNX 7.x component removed/renamed in 8.0", DOC_MKIFS),
    "BG026": ("warning", "Foreground driver blocks the rest of the boot script", DOC_MKIFS),
    "BG027": ("error", "reopen of a console that no driver created", DOC_MKIFS),
    "BG028": ("info", "Shell started without [+session]", DOC_MKIFS),
    "BG029": ("warning", "Hard-coded host SDP path", DOC_SINGLE),
    "BG030": ("error", "Host compiler instead of qcc", DOC_SINGLE),
    "BG031": ("info", "Bare file names used without a [search=...] attribute", DOC_MKIFS),
    "BG032": ("info", "No QNX-specific API found in sources", DOC_SINGLE),
}


def _f(rule, detail, where="", fix=""):
    sev, title, _doc = RULES[rule]
    return Finding(rule, sev, title, detail, where, fix)


def check_project(proj: Project) -> list:
    out = []
    root = proj.root
    rel = lambda p: os.path.relpath(p, root)

    if not proj.buildfiles:
        out.append(_f("BG001", "No *.build file found; mkifs has nothing to build an image from.",
                      fix="Add an image/<name>.build buildfile (see the codelab)."))
    app_names = [cm.name for cm in proj.common_mks if cm.name]

    for bf in proj.buildfiles:
        where_bf = rel(bf.path)
        if not bf.has_bootstrap_block:
            out.append(_f("BG002", "No [virtual=...] .bootstrap block; the image cannot boot.",
                          where_bf, "Add a bootstrap block with startup-* first and the kernel last."))
        boot = [t.split()[-1] if t.split() else "" for _ln, t in bf.bootstrap]
        boot = [os.path.basename(b) for b in boot]
        if bf.bootstrap:
            if not boot[0].startswith("startup"):
                out.append(_f("BG003", f"First bootstrap executable is '{boot[0]}', not a startup-* program.",
                              f"{where_bf}:{bf.bootstrap[0][0]}",
                              "Move the startup-* line to the top of the bootstrap block."))
            kernels = [b for b in boot if b.startswith("procnto")]
            if not kernels:
                out.append(_f("BG004", "No procnto kernel in the bootstrap block.", where_bf,
                              f"Add '{KERNEL}' as the last bootstrap line."))
            elif not boot[-1].startswith("procnto"):
                out.append(_f("BG004", f"Kernel is not last; '{boot[-1]}' follows it.",
                              f"{where_bf}:{bf.bootstrap[-1][0]}",
                              "The kernel must be the last bootstrap executable."))
            if "procnto" in boot:
                out.append(_f("BG005", "SDP 8.0 ships the kernel as procnto-smp-instr.",
                              where_bf, f"Rename procnto to {KERNEL}."))
            kernel_line = next((t for _ln, t in bf.bootstrap if "procnto" in t), "")
            if kernel_line and "PATH=/proc/boot" not in kernel_line:
                out.append(_f("BG017", "Without PATH=/proc/boot the kernel cannot find boot-image binaries by name.",
                              where_bf, "Prefix the kernel line with PATH=/proc/boot."))
        if bf.virtual_cpu and bf.virtual_cpu not in CPUS_80:
            out.append(_f("BG006", f"virtual={bf.virtual_cpu} is not supported by QNX 8.0 (x86_64, aarch64le).",
                          where_bf, "Use virtual=x86_64,... or virtual=aarch64le,..."))
        if bf.virtual_cpu in CPUS_80 and proj.variant_cpus and bf.virtual_cpu not in proj.variant_cpus:
            out.append(_f("BG007",
                          f"Buildfile targets {bf.virtual_cpu} but the project only builds "
                          f"{', '.join(sorted(proj.variant_cpus))} variant(s); the image would "
                          f"contain binaries for the wrong CPU.",
                          where_bf,
                          f"Add an nto/{bf.virtual_cpu}/o variant or change the buildfile CPU."))
        if not bf.has_script_block:
            out.append(_f("BG008", "The kernel will boot and run nothing.", where_bf,
                          "Add a [+script] .script block that starts your services/application."))
        # image contents
        seen = {}
        for e in bf.entries:
            if e.target in seen:
                out.append(_f("BG014", f"'{e.target}' is placed in the image twice "
                                       f"(lines {seen[e.target]} and {e.line}); mkifs keeps only one.",
                              f"{where_bf}:{e.line}", "Remove the duplicate entry."))
            seen[e.target] = e.line
            perms = str(e.attrs.get("perms", ""))
            if perms and ("bin/" in e.target or e.target.startswith("/proc/boot")) and "x" not in perms:
                out.append(_f("BG016", f"'{e.target}' has perms={perms} without execute permission.",
                              f"{where_bf}:{e.line}", "Use perms=+r,+x for executables."))
            host = e.host
            if host and "$" not in host and host not in ("{...}",) and "/" in host \
                    and not host.startswith("/proc/") \
                    and not re.search(r"nto/[^/]+/[og]/", host):
                cand = host if os.path.isabs(host) else os.path.join(root, host)
                cand2 = os.path.join(os.path.dirname(bf.path), host)
                if not (os.path.exists(cand) or os.path.exists(cand2)):
                    out.append(_f("BG015", f"Host file '{host}' for '{e.target}' was not found "
                                           f"(it may appear after building).",
                                  f"{where_bf}:{e.line}",
                                  "Build first, or fix the host path / use ${QNX_TARGET}."))
            base = os.path.basename(e.target)
            if base in REMOVED_80 and base != "procnto":
                out.append(_f("BG025", f"'{base}' was removed/renamed in QNX 8.0; use {REMOVED_80[base]}.",
                              f"{where_bf}:{e.line}", f"Replace {base} with {REMOVED_80[base]}."))
        if RUNTIME_LINKER not in bf.basenames:
            out.append(_f("BG012", "Dynamically linked QNX binaries need the runtime linker "
                                   "reachable as /usr/lib/ldqnx-64.so.2 (usually a link to "
                                   "/proc/boot/libc.so); without it every program fails to start.",
                          where_bf,
                          "Add: [type=link] /usr/lib/ldqnx-64.so.2=/proc/boot/libc.so"))
        if "libc.so" not in bf.basenames:
            out.append(_f("BG013", "No libc.so entry; boot-image programs link against it.",
                          where_bf, "Add libc.so (mkifs autolink may add it, but explicit is safer)."))
        bare = [e for e in bf.entries if "/" not in e.host and "$" not in e.host]
        if bare and not bf.search_paths:
            out.append(_f("BG031", f"{len(bare)} bare file name(s) rely on mkifs default search paths.",
                          where_bf, "Add [search=${QNX_TARGET}/<cpu>/bin:...] for reproducibility."))
        # boot script vs image contents
        cmds = list(script_commands(bf))
        cmd_names = [c for _ln, c, _bg, _raw in cmds]
        for lineno, cmd, _bg, _raw in cmds:
            if cmd in REMOVED_80 and cmd not in ("procnto",):
                out.append(_f("BG025", f"Boot script starts '{cmd}', removed/renamed in QNX 8.0; "
                                       f"use {REMOVED_80[cmd]}.",
                              f"{where_bf}:{lineno}", f"Replace {cmd} with {REMOVED_80[cmd]}."))
            elif cmd not in SCRIPT_BUILTINS and cmd not in bf.basenames:
                out.append(_f("BG009", f"Boot script runs '{cmd}' but no file named '{cmd}' is "
                                       f"placed in the image; it will fail at boot with 'not found'.",
                              f"{where_bf}:{lineno}",
                              f"Add '{cmd}' to the buildfile or fix the script line."))
        for idx, (lineno, cmd, bg, _raw) in enumerate(cmds):
            if cmd.startswith(("devc-", "io-sock", "io-pkt", "pipe", "slogger")) and not bg \
                    and idx < len(cmds) - 1:
                out.append(_f("BG026", f"'{cmd}' runs in the foreground; every later boot-script "
                                       f"line waits forever.",
                              f"{where_bf}:{lineno}", f"Background it: '{cmd} ... &'"))
            if cmd in ("esh", "sh", "ksh") and "[+session]" not in _raw:
                out.append(_f("BG028", f"'{cmd}' usually wants [+session] so it owns the console.",
                              f"{where_bf}:{lineno}", "Write: [+session] esh &"))
        if any(c == "reopen" for c in cmd_names) and not any(c.startswith("devc-") for c in cmd_names):
            out.append(_f("BG027", "The script reopens a console device but no devc-* driver "
                                   "is started to create it.", where_bf,
                          "Start devc-con (or your console driver) before reopen."))
        # application cross-checks
        for name in app_names:
            if name not in bf.basenames:
                out.append(_f("BG010", f"common.mk builds '{name}' but the buildfile never puts "
                                       f"it in the image; you would boot an image without your program.",
                              where_bf,
                              f"Add an entry such as /usr/bin/{name}=.../nto/{bf.virtual_cpu or '<cpu>'}/o/{name}"))
            elif name not in cmd_names:
                out.append(_f("BG011", f"'{name}' is in the image but the boot script never starts it.",
                              where_bf, f"Add '{name} &' to the [+script] block."))

    for cm in proj.common_mks:
        where = rel(cm.path)
        inc = " ".join(cm.includes)
        if "qconfig" not in cm.raw:
            out.append(_f("BG018", "common.mk never includes qconfig.mk, so QNX make variables "
                                   "(MKFILES_ROOT etc.) are undefined.", where,
                          "Add the ifndef QCONFIG / include $(QCONFIG) block."))
        if "qtargets.mk" not in inc:
            out.append(_f("BG019", "common.mk does not end with include $(MKFILES_ROOT)/qtargets.mk; "
                                   "the recursive build has no rules.", where,
                          "Add include $(MKFILES_ROOT)/qtargets.mk as the last line."))
        base = os.path.dirname(cm.path)
        for src in cm.srcs:
            if not os.path.exists(os.path.join(base, src)):
                out.append(_f("BG020", f"SRCS lists '{src}' but the file does not exist.", where,
                              "Fix the SRCS list or add the missing source file."))
        if re.search(r"^\s*CC\s*=\s*(gcc|clang|cc)\b", cm.raw, re.M):
            out.append(_f("BG030", "CC is set to a host compiler; QNX targets must be built with qcc.",
                          where, "Remove the CC override; qtargets.mk selects qcc per variant."))
        if re.search(r"/home/[^/\s]+/qnx\d+", cm.raw):
            out.append(_f("BG029", "Hard-coded SDP install path breaks on every other machine/CI.",
                          where, "Use ${QNX_TARGET} / ${QNX_HOST} from qnxsdp-env.sh."))

    for cpu, variant, path in proj.variant_dirs:
        if cpu in CPUS_LEGACY:
            out.append(_f("BG021", f"nto/{cpu} is a legacy CPU; QNX 8.0 supports x86_64 and aarch64le only.",
                          rel(path), f"Replace nto/{cpu} with nto/x86_64 or nto/aarch64le."))
        if variant not in VARIANTS:
            out.append(_f("BG022", f"'{variant}' is not a recognised QNX variant directory (o, g, ...).",
                          rel(path), "Rename the variant directory to o (optimised) or g (debug)."))
    for cpu, path in proj.cpu_dirs_without_variant:
        if cpu in CPUS_80:
            out.append(_f("BG022", f"nto/{cpu} has no variant subdirectory, so nothing builds for {cpu}.",
                          rel(path), f"Create nto/{cpu}/o with a Makefile including common.mk."))

    # source API scan
    all_libs = {lib for cm in proj.common_mks for lib in cm.libs}
    found_api = False
    for path, text in proj.sources:
        if path.endswith((".h", ".hpp")):
            continue
        for api, (header, lib) in QNX_APIS.items():
            if re.search(rf"\b{api}\s*\(", text):
                if api not in ("socket", "getaddrinfo", "TimerCreate"):
                    found_api = True
                if f"#include <{header}>" not in text and f'#include "{header}"' not in text:
                    out.append(_f("BG023", f"'{api}()' is used but <{header}> is not included.",
                                  rel(path), f"Add #include <{header}>."))
                if lib and lib not in all_libs:
                    out.append(_f("BG024", f"'{api}()' needs LIBS += {lib} in common.mk, "
                                           f"otherwise the qcc link fails.", rel(path),
                                  f"Add {lib} to LIBS in common.mk."))
    if proj.sources and not found_api:
        out.append(_f("BG032", "Sources use no QNX-specific API (ChannelCreate, MsgSend, "
                               "InterruptAttach, slog2, ...); reviewers may ask what makes "
                               "this a QNX program.", "",
                      "Use a QNX IPC/timer/resource-manager API, or document why POSIX is enough."))
    order = {"error": 0, "warning": 1, "info": 2}
    return sorted(out, key=lambda f: (order[f.severity], f.rule, f.where))


def score(findings) -> int:
    s = 100
    for f in findings:
        s -= {"error": 12, "warning": 4, "info": 1}[f.severity]
    return max(0, s)


def grade(s: int) -> str:
    return "A" if s >= 90 else "B" if s >= 75 else "C" if s >= 60 else "D" if s >= 40 else "F"


# --------------------------------------------------------------------------
# Boot graph
# --------------------------------------------------------------------------
def boot_graph(proj: Project) -> dict:
    """Nodes/edges describing the boot sequence implied by the buildfile."""
    nodes, edges = [], []

    def node(nid, label, stage, kind):
        if not any(n["id"] == nid for n in nodes):
            nodes.append({"id": nid, "label": label, "stage": stage, "kind": kind})

    def edge(a, b, label=""):
        edges.append({"from": a, "to": b, "label": label})

    for bf in proj.buildfiles:
        node("bootloader", f"bootloader ({bf.boot_method or '?'}, {bf.virtual_cpu or '?'})", 0, "boot")
        prev = "bootloader"
        for _ln, text in bf.bootstrap:
            name = os.path.basename(text.split()[-1])
            kind = "kernel" if name.startswith("procnto") else "startup"
            node(name, text, 1 if kind == "startup" else 2, kind)
            edge(prev, name, "hands control to")
            prev = name
        node("script", "[+script] boot script", 3, "script")
        edge(prev, "script", "runs")
        prev = "script"
        for _ln, cmd, bg, _raw in script_commands(bf):
            if cmd in SCRIPT_BUILTINS:
                continue
            node(cmd, cmd + (" &" if bg else ""), 4, "service")
            edge("script", cmd, "starts")
            if cmd in bf.basenames:
                node(f"img:{cmd}", f"image:/…/{cmd}", 5, "file")
                edge(cmd, f"img:{cmd}", "loaded from")
            else:
                node(f"missing:{cmd}", f"MISSING: {cmd}", 5, "missing")
                edge(cmd, f"missing:{cmd}", "not in image!")
        for name in [cm.name for cm in proj.common_mks if cm.name]:
            node(f"app:{name}", f"app: {name}", 4, "app")
            if RUNTIME_LINKER in bf.basenames:
                node("ldqnx", RUNTIME_LINKER, 5, "file")
                edge(f"app:{name}", "ldqnx", "dynamic linker")
    return {"nodes": nodes, "edges": edges}


# --------------------------------------------------------------------------
# Safe auto-fixes
# --------------------------------------------------------------------------
def fix_buildfile(bf: Buildfile) -> str:
    """Return buildfile text with safe, mechanical fixes applied."""
    text = "\n".join(bf.lines) + "\n"
    text = text.replace("io-pkt-v6-hc", "io-sock").replace("io-pkt-v4", "io-sock")
    text = re.sub(r"\bio-pkt\b", "io-sock", text)
    text = re.sub(r"\bslogger\b(?!2)", "slogger2", text)
    text = re.sub(r"\bprocnto\b(?!-)", KERNEL, text)
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if KERNEL in line and "PATH=/proc/boot" not in line and "=" not in line.split(KERNEL)[0].replace("PATH", ""):
            lines[i] = line.replace(KERNEL, f"PATH=/proc/boot {KERNEL}", 1) \
                if "PATH=" not in line else line
    text = "\n".join(lines) + "\n"
    additions = []
    if RUNTIME_LINKER not in bf.basenames:
        additions.append(f"[type=link] /usr/lib/{RUNTIME_LINKER}=/proc/boot/libc.so")
    if "libc.so" not in bf.basenames:
        additions.append("libc.so")
    if additions:
        text += "\n# --- added by BootGraph --fix ---\n" + "\n".join(additions) + "\n"
    return text
