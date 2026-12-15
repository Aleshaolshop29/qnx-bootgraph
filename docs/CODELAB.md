# Codelab: Why your QNX image boots to nothing

### A field guide to mkifs buildfile consistency on QNX 8.0, with BootGraph

*Written for the QNX Global Hackathon 2026 (Best Codelab/Tutorial). All
commands run on your host. Steps 1–6 need no QNX licence; step 7 uses the
free QNX Everywhere SDP 8.0 if you have it.*

---

## What you will learn

1. How a QNX 8.0 system image is actually assembled — and why `mkifs`
   succeeding does **not** mean your program is in the image, or will run.
2. The four artifacts that must agree (`common.mk`, variant directories, the
   mkifs buildfile, your sources) and the classic ways they silently
   disagree.
3. How to read a boot graph: bootloader → `startup-*` →
   `procnto-smp-instr` → boot script → services → your application.
4. How to write a minimal QNX service the idiomatic way (channel + pulse
   timer + `MsgReceivePulse`) and boot it from a buildfile.
5. How to gate all of it in CI so the black-screen evening never happens
   again.

**Time:** about 45 minutes. **You need:** Python 3.9+, git. Optional for
step 7: QNX SDP 8.0 via
[QNX Everywhere](https://qnx.software/en/developers/get-started/qnx-everywhere)
(free, non-commercial) and QEMU.

---

## Step 0 — Get the code

```sh
git clone https://github.com/Aleshaolshop29/qnx-bootgraph.git
cd qnx-bootgraph
python3 -m unittest discover -s tests   # 23 tests, all green
```

The repo contains a tiny QNX service twice: `examples/heartbeat/` (correct)
and `examples/broken/` (the same project with seeded faults). We will break
things on purpose, watch BootGraph catch them, then fix them.

## Step 1 — Meet the patient

`examples/heartbeat/heartbeat.c` is a complete QNX program. Read it now;
three ideas matter:

- **`ChannelCreate()` / `ConnectAttach()`** — QNX IPC is message passing
  through channels. A channel is how other threads (and the kernel) talk
  to you.
- **A timer that sends a *pulse*** — `SIGEV_PULSE_INIT` + `TimerCreate`
  turns "every second" into a small non-blocking message delivered to your
  channel. No polling loop, no `sleep()` drift: the microkernel wakes you
  exactly when the pulse arrives.
- **`MsgReceivePulse()`** — your main loop blocks here. On QNX, blocking
  on a channel *is* the event loop.

> **Checkpoint:** you can point at the line where the pulse is armed and
> the line where it is received. That pair is the heartbeat of half of all
> QNX services.

## Step 2 — How the build knows what to build

QNX uses *recursive make*. Look at the tree:

```
examples/heartbeat/
  Makefile                 LIST=nto
  common.mk                NAME=heartbeat, SRCS=heartbeat.c
  nto/Makefile             LIST=x86_64 aarch64le
  nto/x86_64/Makefile      LIST=o
  nto/x86_64/o/Makefile    include ../../common.mk
  nto/aarch64le/o/Makefile include ../../common.mk
```

The pathname *is* the configuration: `nto/x86_64/o` tells the QNX
makefiles OS=`nto`, CPU=`x86_64`, variant=`o` (optimised), so `qcc` is
invoked as `qcc -Vgcc_ntox86_64`. `common.mk` must include `qconfig.mk`
(so `MKFILES_ROOT` exists) and end with
`include $(MKFILES_ROOT)/qtargets.mk` (the actual rules). QNX 8.0 supports
exactly two CPUs — `x86_64` and `aarch64le`; 32-bit `armle-v7`/`x86`
directories are leftovers from 7.x.

> **Checkpoint:** `cat examples/heartbeat/common.mk`. Find `NAME=heartbeat`.
> Remember that name — step 4 is about what happens when the image
> disagrees with it.

## Step 3 — Anatomy of a buildfile

`examples/heartbeat/image/heartbeat.build` is the recipe `mkifs` turns
into a bootable image. It has four parts:

```text
[search=${QNX_TARGET}/x86_64/bin:...]        # where bare names are found

[virtual=x86_64,bios +compress] .bootstrap = {
    startup-x86                               # FIRST: hardware bring-up
    PATH=/proc/boot ... procnto-smp-instr     # LAST: the microkernel
}

[+script] .script = {                         # run by the kernel at boot
    devc-con -n9 &                            # console driver, backgrounded
    waitfor /dev/con1
    reopen /dev/con1
    heartbeat &                               # our service
    [+session] esh &                          # shell owns the console
}

[type=link] /usr/lib/ldqnx-64.so.2=/proc/boot/libc.so
libc.so
devc-con
esh
[perms=+r,+x] /usr/bin/heartbeat=../nto/x86_64/o/heartbeat
```

Rules of thumb the documentation insists on:

- The **startup program is first**, the **kernel is last** in the
  bootstrap block. Nothing else is negotiable.
- `PATH=/proc/boot` on the kernel line is how boot-image binaries are
  found by name.
- Every dynamically linked program needs the **runtime linker** reachable
  as `/usr/lib/ldqnx-64.so.2`, conventionally a link to
  `/proc/boot/libc.so`. Forget it and *every* program fails to start, with
  no useful error.
- Drivers in the boot script run in the **background** (`&`). A foreground
  `devc-con` means every later line waits forever — the classic
  black-screen boot.
- The script can only start binaries that are **actually placed in the
  image** by the entries below it. `mkifs` does not check this for you.

## Step 4 — Break it, then diagnose it

Now the broken twin. First, try to spot the faults by eye:

```sh
cat examples/broken/image/heartbeat.build
```

Then ask BootGraph:

```sh
python3 -m qnxbootgraph check examples/broken
echo "exit code: $?"     # 1 = errors found; use this as a CI gate
```

You should see **9 errors, score 0/100**, including:

| Rule | What it means |
|---|---|
| BG007 | Buildfile says `x86_64`, but only `nto/aarch64le/o` exists — wrong-CPU binaries |
| BG009 | Script runs `heartbeatd`; no such file is in the image (typo!) |
| BG010 | `common.mk` builds `heartbeat`, but it is never put in the image |
| BG012 | No `ldqnx-64.so.2` link — nothing dynamic would start |
| BG014 | `esh` placed in the image twice |
| BG025 | `io-pkt-v6-hc` and `slogger` were removed in QNX 8.0 (use `io-sock`, `slogger2`) |
| BG026 | `devc-con` in the foreground blocks the whole boot script |

Notice what kind of bugs these are: **no single file is wrong on its own.**
Each finding is a *disagreement between artifacts* — which is why
compilers and `mkifs` sail straight past them, and why you only find out
at boot, on hardware, at the worst possible time.

> **Checkpoint:** run `python3 -m qnxbootgraph explain BG009` and follow
> the link to the official `mkifs` documentation. Every rule carries its
> source.

## Step 5 — See the boot before you boot it

```sh
python3 -m qnxbootgraph check examples/heartbeat --graph
python3 -m qnxbootgraph check examples/broken --html report.html
```

Open `report.html`: the SVG boot graph draws bootloader → startup →
kernel → script → services, and paints anything the script starts but the
image lacks in red (`MISSING: heartbeatd`). Reading a boot graph top to
bottom is reading your boot sequence — if a node you expect is not there,
or a red node is, you have found your bug without touching hardware.

## Step 6 — Fix it (by hand, then automatically)

Fix `examples/broken` yourself first — the findings tell you exactly
what to change. When `check` reports 100/100 you have rebuilt
`examples/heartbeat`. Then see which fixes are mechanical:

```sh
python3 -m qnxbootgraph check examples/broken --fix fixed.build
```

`--fix` renames removed 7.x components (`io-pkt` → `io-sock`,
`slogger` → `slogger2`, `procnto` → `procnto-smp-instr`), adds
`PATH=/proc/boot`, and appends the missing runtime-linker link and
`libc.so`, printing a unified diff. It deliberately does **not** invent
your application entry or guess your CPU — those are decisions, not
typos, and a tool that silently guesses them would be lying to you.

## Step 7 — Build and boot for real (optional, needs SDP 8.0)

With the free QNX Everywhere licence installed:

```sh
source ~/qnx800/qnxsdp-env.sh     # QNX_HOST, QNX_TARGET, qcc on PATH
qcc -V                            # gcc_ntox86_64, gcc_ntoaarch64le, ...
cd examples/heartbeat
make                              # recursive make -> nto/x86_64/o/heartbeat
cd ../.. && python3 -m qnxbootgraph check examples/heartbeat   # the gate
cd examples/heartbeat
mkifs image/heartbeat.build heartbeat.ifs
```

Boot `heartbeat.ifs` in QEMU (or build a ready-made guest with the SDP's
`mkqnximage`). Expected console output:

```text
BootGraph heartbeat image starting...
heartbeat: running, one pulse per second
heartbeat: beat 1
heartbeat: beat 2
...
```

For a Raspberry Pi 5, keep the same project: the `nto/aarch64le/o`
variant already builds, so change the buildfile's `virtual=` boot method
and `search` CPU to `aarch64le`, re-run BootGraph (BG007 will complain
until buildfile and variants agree — that is the point), then `mkifs`.

## Step 8 — Put it in CI

```yaml
# .github/workflows/qnx.yml (excerpt)
- name: BootGraph consistency gate
  run: python3 -m qnxbootgraph check path/to/your/qnx/project --json > bootgraph.json
```

Exit code `1` fails the job on any error-severity finding, before anyone
burns an image. The JSON includes the full boot graph, so a dashboard can
diff "what boots" between commits.

---

## Troubleshooting field guide

| Symptom at boot | Likely rule | Fix |
|---|---|---|
| Black screen, nothing after bootloader | BG003/BG004 | startup first, kernel last in `.bootstrap` |
| Kernel boots, script never progresses | BG026 | background your drivers (`&`) |
| `heartbeatd: not found` (or silence) | BG009 | script name ≠ image contents; check spelling and entries |
| Image boots, your program simply absent | BG010/BG011 | add the binary to the buildfile *and* start it in the script |
| Every program fails to start | BG012 | add the `ldqnx-64.so.2` link |
| Works on QEMU, dead on the board (or vice versa) | BG007 | buildfile CPU ≠ variant CPU |
| `io-pkt` / `slogger` not found after 8.0 upgrade | BG025 | `io-sock` / `slogger2` |
| Link error for `socket()` | BG024 | `LIBS += socket` in `common.mk` |

## Exercises

1. Delete the `[type=link]` line from the good buildfile. Which rule
   fires, and what would the boot symptom be?
2. Rename `NAME=heartbeat` to `NAME=heart` in `common.mk` only. How many
   findings appear, and why is that the *right* number?
3. Add a second service that uses `socket()`. Watch BG023/BG024 guide you
   to the header and `LIBS` entry before `qcc` ever runs.
4. Port the image to `aarch64le` on paper: change only the buildfile,
   run the check, and let BG007 tell you what else must change.

## References (official QNX SDP 8.0 documentation)

- mkifs buildfiles: <https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/m/mkifs.html>
- The `common.mk` file: <https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.prog/topic/make_convent_COMMONMAN.html>
- A single application (recursive make): <https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.prog/topic/make_convent_Single_application.html>
- QNX Everywhere (free SDP 8.0): <https://qnx.software/en/developers/get-started/qnx-everywhere>
- BootGraph source and rule list: `python3 -m qnxbootgraph rules`
