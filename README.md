# BootGraph for QNX 8.0 — see your QNX boot before you boot it

**Category: Developer Tooling & Host Tools** · QNX Global Hackathon 2026
**Codelab:** [docs/CODELAB.md](docs/CODELAB.md) — *Why your QNX image boots to
nothing: a field guide to buildfile consistency*

## The problem

A QNX system image is assembled from artifacts that must agree with each
other, but nothing checks that agreement before you boot:

| Artifact | Says |
|---|---|
| `common.mk` | "the build produces a program called `heartbeat`" |
| `nto/<cpu>/<variant>/` | "…for `aarch64le`, optimised" |
| `image/*.build` (mkifs buildfile) | "the image is for `x86_64` and starts `heartbeatd`" |
| boot script inside the buildfile | "run these binaries, in this order" |
| C sources | "I call `ChannelCreate()` and `socket()`" |

When they disagree, `mkifs` still succeeds and QEMU still boots — you just
get a black screen, a dead shell, or an image that never contained your
program. Every QNX newcomer loses an evening to this. BootGraph finds the
disagreements on the host, in milliseconds, **with no QNX licence, no SDP
install and no target hardware**.

## What it does

BootGraph parses the buildfile, `common.mk`, the variant tree and the C/C++
sources, builds the **boot graph** implied by your image
(bootloader → `startup-*` → `procnto-smp-instr` → boot script → services →
your application → runtime linker), and cross-checks the artifacts against
each other with 32 rules, each linked to the official QNX SDP 8.0
documentation:

- bootstrap order (startup first, kernel last), `PATH=/proc/boot`
- buildfile CPU vs. the CPUs your variant directories actually build
- boot script launches a binary the image does not contain (**BG009**)
- application built by `common.mk` but never placed in the image (**BG010**),
  or placed but never started (**BG011**)
- missing `ldqnx-64.so.2` runtime-linker link / `libc.so`
- duplicate image paths, non-executable permissions, dangling host paths
- QNX 7.x leftovers removed in 8.0 (`io-pkt` → `io-sock`, `slogger` →
  `slogger2`, plain `procnto` → `procnto-smp-instr`, 32-bit CPU dirs)
- foreground drivers that block the rest of the boot script, `reopen` of a
  console no driver created
- `common.mk` hygiene: missing `qconfig.mk`/`qtargets.mk` includes, missing
  `SRCS` files, host `gcc` instead of `qcc`, hard-coded SDP paths
- source scan: QNX APIs used without their headers, or needing a library
  (`socket` → `LIBS += socket`) that `common.mk` does not list

It prints a scored report (0–100), can emit JSON for CI, a self-contained
HTML report with an SVG boot graph, and can apply the safe mechanical fixes
for you (`--fix`) with a unified diff.

## Quick start (host tool — no QNX licence needed)

Requires Python 3.9+ standard library only. No dependencies.

```sh
git clone https://github.com/Aleshaolshop29/qnx-bootgraph.git
cd qnx-bootgraph

# The deliberately broken example: 9 errors, score 0/100
python3 -m qnxbootgraph check examples/broken

# The fixed example: score 100/100, exit code 0
python3 -m qnxbootgraph check examples/heartbeat --graph

# HTML report with the boot graph, JSON for CI, and auto-fixes
python3 -m qnxbootgraph check examples/broken --html report.html
python3 -m qnxbootgraph check examples/broken --json
python3 -m qnxbootgraph check examples/broken --fix fixed.build

python3 -m qnxbootgraph rules          # all 32 rules + QNX doc links
python3 -m qnxbootgraph explain BG009  # one rule in detail
python3 -m unittest discover -s tests  # 23 tests
```

Example output (broken example, abridged):

```
BootGraph report for examples/broken
Score 0/100 (grade F)  errors=9 warnings=4 info=2

✗ [BG007] Buildfile CPU disagrees with built variant CPUs
    Buildfile targets x86_64 but the project only builds aarch64le variant(s);
    the image would contain binaries for the wrong CPU.
✗ [BG009] Boot script launches a binary that is not in the image
    Boot script runs 'heartbeatd' but no file named 'heartbeatd' is placed in
    the image; it will fail at boot with 'not found'.
✗ [BG010] Application built by common.mk is not in the image
    common.mk builds 'heartbeat' but the buildfile never puts it in the image;
    you would boot an image without your program.
✗ [BG012] Missing ldqnx-64.so.2 runtime-linker link
    ...
! [BG026] Foreground driver blocks the rest of the boot script
    'devc-con' runs in the foreground; every later boot-script line waits forever.
```

Exit code is `1` when any error-severity finding exists, so it drops
straight into CI as a pre-`mkifs` gate.

## The sample QNX application

`examples/heartbeat/` is a complete, minimal QNX 8.0 project: a service
that uses the idiomatic QNX pattern for periodic work — `ChannelCreate()`,
`ConnectAttach()`, a POSIX timer delivering a **pulse**, and
`MsgReceivePulse()` — plus the recursive-make tree and an mkifs buildfile
that boots it. `examples/broken/` is the same project with seeded faults
for the demo and the codelab.

### Build and run instructions (QNX side)

- **QNX version:** QNX SDP 8.0 (QNX Everywhere, free for non-commercial use:
  <https://qnx.software/en/developers/get-started/qnx-everywhere>)
- **Target:** QEMU `x86_64` (buildfile as shipped) or Raspberry Pi 5 /
  `aarch64le` (change `virtual=x86_64,bios` to your board's boot method and
  the `search` CPU; the `nto/aarch64le/o` variant is already in the tree)
- **Toolchain:** `qcc` from SDP 8.0 — targets `gcc_ntox86_64` and
  `gcc_ntoaarch64le`, selected automatically by the recursive makefiles

```sh
source ~/qnx800/qnxsdp-env.sh        # sets QNX_HOST / QNX_TARGET, PATH
cd examples/heartbeat
make                                 # builds nto/x86_64/o/heartbeat and
                                     # nto/aarch64le/o/heartbeat with qcc
python3 -m qnxbootgraph check .      # (from repo root) gate before mkifs
mkifs image/heartbeat.build heartbeat.ifs
# Boot heartbeat.ifs in QEMU (or use mkqnximage from the SDP); the console
# shows "heartbeat: beat 1", "heartbeat: beat 2", ... once per second.
```

## QNX 8.0 evidence map

| Evidence | Where |
|---|---|
| QNX-specific APIs (`ChannelCreate`, `ConnectAttach`, `MsgReceivePulse`, pulse timer) | `examples/heartbeat/heartbeat.c` |
| QNX recursive-make buildfiles (`qconfig.mk`, `recurse.mk`, `qtargets.mk`, `common.mk`, variant dirs) | `examples/heartbeat/Makefile`, `common.mk`, `nto/**/Makefile` |
| mkifs buildfile (bootstrap, `[+script]`, `ldqnx-64.so.2` link, search paths) | `examples/heartbeat/image/heartbeat.build` |
| Host tool whose entire output is about building/analysing QNX 8.0 software | `qnxbootgraph/core.py` (parsers + 32 rules), `cli.py`, `report.py` |
| Boot-graph model of a QNX image | `boot_graph()` in `core.py`, SVG in `report.py` |
| Tutorial teaching a QNX 8.0 task with the tool | `docs/CODELAB.md` |

## Architecture

```
qnxbootgraph/
  core.py    buildfile/common.mk/source parsers, 32 cross-artifact rules,
             boot-graph builder, safe auto-fixes, QNX 8.0 fact table
  report.py  text / JSON / self-contained HTML+SVG reporting
  cli.py     check | graph | rules | explain
examples/
  heartbeat/ working QNX 8.0 project (pulse-timer service + image)
  broken/    same project, seeded faults (demo + tests)
tests/       23 unit tests (parsers, every rule family, graph, fix, CLI)
docs/CODELAB.md  step-by-step tutorial (Best Codelab/Tutorial entry)
```

## Honest limitations

BootGraph is a host-based analysis tool. The sample application and image
were **not** compiled with `qcc`, packed with `mkifs`, or booted in QEMU
during development, because SDP 8.0 requires a myQNX account and a processed
licence, which the build environment did not have; there is no public,
login-free download of `qcc`/`mkifs`, and no unofficial copies were used.
Everything BootGraph checks is derived from the official QNX SDP 8.0
documentation (each rule links to its source page), and the build/run steps
above are the documented SDP 8.0 flow for anyone with the free QNX
Everywhere licence. The checks are lexical/structural — no preprocessor or
macro expansion — so false positives are possible on exotic buildfiles;
that is why findings carry severity, an explanation and a suggested fix
rather than silently rewriting your files (except the explicit `--fix`).

## Licence

MIT — see [LICENSE](LICENSE).
