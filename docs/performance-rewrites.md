# Performance: complete-rewrite opportunities

Audit of 2026-12-08 (fork `VenusIsJaded/OneOS` at `ac721d5`): the shell
switcher, the Kotlin app, the native helpers and the overlay build, checked
against current kernel/Android practice. This page ranks *replacements*, not
tweaks. The tweak vein ("batch the forks in shell") is largely exhausted —
see the perf commits on `genspark_ai_developer` and `ac721d5` — and what
remains is structural: work done per switch that could be done once, work
done by fork/exec that could be syscalls in one process, and work done by
polling that could be events.

Unit costs measured on the S25 Ultra (in-tree): one busybox fork/exec is
~5–7 ms (104 binds: 580–770 ms sequential, `guest_prepare.sh:112`), one
external `printf` under mksh ~12 ms (104 lines = 1.3 s,
`guest_prepare.sh:131`), an in-process syscall ~0.02 ms. Anchor budget:
run 32's switch black gap was 31.6 s, 23 s of it `guest_prepare.sh`
(`oneos_switch.sh:1342`); setup is ~15 min; in-place return ~50 s to unlock
(`docs/inplace-return.md:11`).

## The target shape

One resident native daemon on the host (started once by the existing
hash-pinned launcher), one compiled session plan per
(image SHA, profile, host fingerprint, flags) built at setup time, and a
pre-built guest mount namespace held detached by the daemon. A switch then
is: clone/attach the pre-built tree, apply the delta (props via the private
property domain, display state, new/changed apps), exec zygote. A return
is: kill the guest cgroup, thaw the frozen host framework. Everything
deterministic moves from per-switch to setup/idle time; everything
reactive moves from polling shells to one epoll loop.

## Ranked rewrites

### 1. Native prepare engine + compiled manifest (replaces per-switch rebuilding)

`guest_prepare.sh` sections 1–9 (`:342`–`:13659`) re-derive and re-execute
the same ~330 mount sites, 634 mkdir/chmod/chown/chcon sites and 133 umount
sites on every switch, in one sequential mksh. The mount plan
(`guest_prepare.sh:136-231`) only parallelises workers that still fork
busybox per bind (ceiling 270–360 ms where in-process is tens of ms).

Replace execution with one native helper (the `guest_root.c` precedent)
running a plan file: `open_tree`/`move_mount` (Linux 5.2+, present on every
supported GKI), `mount`, `mkdir`, `fchownat`, `fchmodat`, `lsetxattr` — no
fork per op, no `mount|grep` re-scans (§3.8 of the audit: ~60 idioms in
prepare alone). Compile the plan once at staging time in `oneos_root.sh`,
keyed by a stamp like `system.raw.id`; per switch, validate the stamp and
run the delta only. Holding the built tree as a detached mount
(`open_tree(OPEN_TREE_CLONE)`) in the daemon removes even the plan
execution from the switch path; `OPEN_TREE_NAMESPACE` (Linux 6.15+,
Android 17 GKI 6.18 hosts) is a further probe, not a dependency.
Expected: most of the 23 s prepare budget.

### 2. Ship the property domain, then the binder domain (deletions, not optimisations)

Both are proven on-device and unwired (`docs/guest-property-domain.md`,
`docs/guest-binder-domain.md`, commits `9067e8a`/`d79039b`).

- Property first (independent): a private `/dev/__properties__` area +
  broker deletes `guest_props.sh`'s copy/override/restore machinery
  (3,115 lines; ~150 sites doing resetprop+getprop verify per property at
  `:104-128`, a documented 22 s retry at `:98-102`, both `/data/property`
  copies at `:2966,2975` gone). Prerequisite: the broker must map the area
  in-process — as prototyped it forks `resetprop` per write
  (`property_broker.c:47-57`), serialising guest boot behind process
  creation — plus `ro.*` write-once and SELinux/`property_contexts`
  checks (doc items 1–3).
- Binder second (riskiest, largest structural saving): own binderfs +
  servicemanager domain lets the host framework be *frozen* (cgroup v2
  freezer, present on Android 12+ kernels) instead of stopped and
  rebuilt. That deletes switch `[4b/6]` teardown and most of return's
  serial composer/SurfaceFlinger/audio/camera/zygote restart
  (`return_to_oneui.sh`, Gates A–C), replacing the ~50 s in-place return
  (or the reboot fallback) with freeze/thaw. Blockers are the doc's:
  which host services to bridge/re-publish, and SELinux (the session is
  permissive today, `docs/inplace-return.md:287-313`).

### 3. Setup (Prepare) single-pass pipeline

The 15-minute setup reads/hashes the same bytes 3–5 times: download-verify
(`SetDownloader.kt:140-190`), app-side stream hash (`PrepareJob.kt:555-562`),
root-side `sha256sum` of the `.part` (`oneos_root.sh:1697-1702`), `finish`
re-hash of every file (`oneos_root.sh:1478,1862`), then `status.list`
re-hash on every later check — for ~700 MB of set files and a 6–12 GB raw
image each time (`GZIPInputStream` single-threaded at `PrepareJob.kt:663`;
`keep-raw` re-hashing 12 GB "for minutes", `oneos_root.sh:2626`).

Replace with one pass per payload: hash fused into the download/write loop
on both sides, record `(dev:ino:size:mtime, sha256)` once, and verify by
stat identity thereafter (the `system.raw.id` pattern,
`oneos_root.sh:1518-1525`, generalised; full hash only on mismatch or at
`finish`). Let root copy app-storage files directly
(`copy_file_range`, reflink where the fs allows) instead of piping
app→su→`head -c`. Re-master images as zstd and decompress root-side with a
native parallel inflater (ARMv8 SHA-extension hashing in the same native
pass). Optionally enable fs-verity on the staged raw image so integrity is
checked per page on read instead of per file up front. Expected: removes
2–3 full reads of every payload; the largest single setup-time win.

### 4. Move all rendering/patching/compiling from switch time to staging time

Everything deterministic per (image, host, flags) is currently redone per
switch:

- 11 runtime binary patchers (`guest_prepare.sh:2866`ff): `cp` whole file,
  4–17× `printf|dd bs=1 seek=` (211 sites, 2 forks each, printf external),
  `sha256sum` src+out, then the caller hashes again — services.jar ≥3× per
  switch; the ScreenRecorder patch has no cache at all (`:5535`). The
  Python generators already exist off-device; build every flag variant at
  staging in `make-overlays.sh`, bind the result, zero per-switch patching.
  Interim: one native patcher process, reflink/`copy_file_range` copy,
  `pwrite` all hunks, one fused hash, consuming the preflight digest map
  (`oneos_switch.sh:264-289`).
- `odrefresh` blocks zygote up to 300 s ×3 attempts on a jar-set change
  (`guest_start.sh:4046-4090` → exec at `:4570`). Precompile the boot image
  at setup under the existing checksum stamp (`:4025-4044`), hardlink in at
  switch. Same treatment for the guest app dexopt first pass: the compile
  worker (`guest_prepare.sh:10295`ff) exists because guest apps boot
  uncompiled; a setup-time dress-rehearsal boot that captures ART profiles
  and pre-AOTs boot classpath + system_server + launcher removes both the
  per-boot `odrefresh` and most first-boot dexopt heat.
- Settings/display/packages XML editing per switch (`seed_settings`
  ~8 forks/key, `guest_prepare.sh:7324-7345`; display XML passes
  `:7561-7680`; `packages.xml` awk `:8660`ff): template at staging, or one
  native editor invocation with all keys.
- 33 heredoc helper scripts (~1,100+ generated lines per chain,
  `guest_prepare.sh:378,9936,10072,10141,10295,10495…`): ship as staged
  assets under `files.sha256`, written once.

### 5. `check_host_apex.sh`: stop reading every APEX file twice per switch

Four calls per round trip (`oneos_switch.sh:2116,2221,2230`,
`return_to_oneui.sh:1678`); each from-disk run does `sync` +
`drop_caches` then `cat`s every file of every `/data` APEX module to
`/dev/null` (`check_host_apex.sh:28-33,85-91`) — GB-scale cold I/O that
evicts the page cache the guest boot then needs, immediately before boot.
Replace with dm-verity status + `LOOP_GET_STATUS64` + sampled reads,
digest-stamped per boot (extend the existing stamp, `:23-26`); after-setup
becomes a cheap manifest re-check. Self-contained; do first.

### 6. One-pass native `/data` metadata walker

Five passes re-walk the same staged trees per switch: 5b relabel
(`guest_prepare.sh:9069-9223`, 13 parallel `chcon -R` plus per-package
grouped `chcon -R` over ~948 trees), 5c ownership (`:9224`ff), 5.9
(`:8503-8560`), then two more inside the generated `fix_app_dirs.sh` and
`ensure_app_storage.sh`. Warm-boot sentinels (`:9154,9187`) already prove
most of this is idempotent — so bake labels/owners/modes into the stage at
setup and apply diffs only, in one `openat2`/fts traversal in the rewrite-1
helper: read `packages.list` once (≥6 passes parse it today), compute in
process, write only changes. Probe idmapped mounts (`mount_setattr`,
Linux 5.12+) for the uid-remap cases before assuming chown is needed at
all; SELinux/installd semantics decide.

### 7. One event-driven supervisor (replaces keepers, activator, polling)

`oneos_switch.sh:4075-6817` generates a 2,743-line activator heredoc per
switch with 313 `nsenter` + 117 `settings` + 38 `dumpsys` sites — each
`nsenter … settings/pm` is busybox fork + setns + sh + Java fork.
`guest_start.sh` polls `service check | grep` + `sleep` per service and
runs 7 bootanim pollers up to 600 iterations (`:951,2590,2872…`); 286
`sleep` sites across the session scripts; ~33 `setsid` keeper/watchdog
shells (panel, audio, call, charge, heat, brightness bridges, dt2w…).

Replace with one daemon entered into the guest namespace once (precedent:
`socket_exec.c`, the `OneOS*` dex stubs), `epoll` over `timerfd`, `pidfd`,
inotify/fanotify, `__system_property_wait` on the private property area,
and `ServiceManager` service listeners instead of `service check` loops.
Settings/PM/WM operations go in-process, not via `cmd` forks. The same
shape serves return Gates B/C waits. Teardown becomes `cgroup.kill`
(Linux 5.14+) on the guest cgroup instead of repeated `/proc` scans.
Host-side, the same daemon pattern replaces the app's per-operation
`su -c` spawns: keep the hash-pinned launcher as the one-time entry
(`RootScript.kt:360-429` re-hashes the 204 KB script on *every* verb),
then a framed socket protocol — `receive-all` alone removes ~100 forks
(3 threads each, `RootShell.kt:55-164`) per setup. The guest app's
per-call `/system/xbin/su` (`GuestRuntime.kt:19-50`) folds into the same
protocol.

### 8. Overlay build: dex-level patching in one process, incremental by SHA

`scripts/make-overlays.sh` (2,523 lines) per build: ~19 apktool
decode/build pairs expand every jar to smali text (~46k classes for
framework.jar), 111 separate `python3 -I` patcher processes re-walk the
decoded trees (40 patchers on services alone, 76 of 148 patchers walk
whole trees; ~1M file reads to change a handful of invokes, regex ×3 per
line, no `bytes.find` prefilter), apktool reassembles everything, the
script splices back only touched dex, then `check-dex.py`/`dexdump`
re-parses it all (`make-overlays.sh:1354,2523`). Plus 121 `debugfs`
image opens (`:39`, 64 `in_image` + 57 `dump`), a `sleep 1; touch` mtime
marker hack (`:383`), ~11 serial aapt2 RRO chains, and zero parallelism,
zero incremental cache — every patcher tweak costs a full rebuild (the
reason `patch-built-jar.sh` exists).

Replace with: one dexlib2 driver process (dexlib2 3.0.10 is already a
dependency, used read-only by the app) that loads each jar once, applies
all guard patchers as instruction edits in-process over a shared lazy
file index, and splices dex back; apktool only where classes are added or
the 64K method-ref split forces it (`dex-split-move`). The in-tree in-place
DEX editors (`scripts/coloros-*-runtime-patch.py`,
`switcher/patches/pixel_camera_native.py`) prove the shape; a shared
library collapses their ten duplicated parsers. Wrap it in a
content-addressed cache keyed by (image SHA, patcher contents, tool
version) — the runtime set system is already SHA-named — with bounded
parallelism across jars/RROs (precedent: the mount plan), and one
`debugfs` session. Tests (316 `subprocess.run` calls spawn a fresh
interpreter per assertion) call patchers in-process against shared
fixtures. Expected: patch-one-patcher rebuilds drop from full-build to
one jar.

### 9. One dynamic multicall native binary (replaces six static ones)

Shipped natives total 6.54 MB, of which four ~890 KB static-Bionic
binaries (`zygote_exec`, `socket_exec`, `oneos_essential_key`,
`oneos_bpf_ringbuf`) expose ≤330 lines each — static Bionic drags in all
of libc for two `bind()`s and an `execve`. The phone always has Bionic;
dynamic `oneos_btaudio` (157 KB) and `oneos_c2nrect.so` (3.8 KB) already
prove it in-tree. `guest_root.c` already multiplexes six modes by argv
(`:402-424`); grow it into the one daemon of rewrite 7: zygote-launch,
socket-exec, `binderfs_add` (one ioctl — not an 870 KB binary),
property broker with in-process area mapping, BPF pin batch (all pins per
boot in one invocation instead of ~4 execs each re-raising
`RLIMIT_MEMLOCK` and re-scanning the pin dir, `oneos_bpf_ringbuf.c:103-146`),
essential-key watcher, su server with grants/`packages.list` cached by
mtime/inotify (today re-scanned per `RUN`, `guest_root.c:136-147`), and
the ptrace injector folded into `--launch`: today boot forks zygote under
ptrace, SIGSTOPs it, then execs the external 509 KB `zygisk-ptrace64`
whose source is not even in-tree (NeoZygisk pin + 319-line patch,
`third_party/guest-runtime/`), while shell polls for its socket
(`guest_runtime.sh:797-800`). Vendor the ptracer and inject in-process.
Floor regardless of the merge: `-Os -flto`, consistent `--strip-all`
(only `guest_root` gets it today; `.eh_frame` alone is ~110 KB of
`zygote_exec`), and `-Wl,-z,max-page-size=16384` on shipped ELFs for
16 KB-page hosts (NDK 28 default; verify, don't assume). Also flip
`oneos_btaudio` to its existing notification-driven registration
(`oneos_btaudio.cpp:677-693`) by default — today it re-registers its
servicemanager name every second for the whole session (`:711-719`).

### 10. App: R8 + shrink + baseline profiles; stop re-hashing the stage on every resume

- `:app` release: `isMinifyEnabled = false`
  (`app-android/app/build.gradle.kts:693`), no shrinkResources, no baseline
  profile — while `:guest` R8-minifies the same SESL stack with one
  `-dontwarn` (`app-android/guest/build.gradle.kts:54-56`).
  The one real blocker is reflective `BuildConfig` pin lookup
  (`AppAssets.kt:55-61`); replace with a generated map, enable R8 full
  mode + shrinkResources (AGP 9.4.1's optimised shrinking is then
  automatic), and generate a Baseline Profile from the
  Launcher→Home journey. Probe-class APKs drop from ~38 MB unshrunk;
  install dexopt and cold start improve with them.
- Remove dexlib2 (+Guava) from the app: it exists only to derive the
  host installd table on-device (`HostInstalldTable.kt:84-107`, whole-dex
  `readBytes`). Ship/bundle tables keyed by `services.jar` SHA-256
  (rewrite 3's stat-identity record already computes that SHA), or parse
  the one stub with a ~100-line hand parser.
- `StageCheck` FULL on every Home resume (2-min cache,
  `Readiness.kt:26`) re-hashes ~700 MB via `status.list:64-75` and
  base64-frames everything through `probe.sh`. Stat-identity comparison
  (rewrite 3) makes resume one stat walk; merge the 3 spawns of a FULL
  check into 1.
- UI: bind-don't-rebuild. `EditionHome.redraw()` rebuilds the whole tree
  on the main thread per tick (`EditionHome.kt:310-367`), `gates()`
  re-reads patch manifests per call (`StageCheck.kt:206-209`); guest
  `MainActivity` rebuilds all cards per 2 s poll. Cache row holders,
  update text/icon only, move gate evaluation off-main keyed by
  `StageCheck.Result.at`, RecyclerView+DiffUtil for lists. Not Compose:
  SESL widgets are Views; wrapping them would add cost and risk the look.
  Decode carousel artwork to view size (`OsArtworkView.kt:91-97` decodes
  full-res; `ContributorAvatars.kt:83-88` already samples correctly) and
  dedup the byte-identical w600dp webp headers.
- JSON is fine (custom writer, tiny `org.json` reads) — do not add a
  serialisation library.

### 11. Packaging decisions the current split already made moot

- The fold/s26/s25 series APKs (`packages/series.txt`, `ApkSeries.kt`)
  save **zero bytes** since sets became download-by-hash (`packSets=false`
  default): same dex, same artwork, same scripts — only a hard failure
  for other-series sets. Either ship one universal APK or make the split
  real (per-series script/artwork subsets). Do not keep the middle state.
- Move the 24 MB `sessionScripts` pack
  (`app/build.gradle.kts:154-231`, incl. 14 MB `guest_vector.bundle`) out
  of the APK into hash-addressed downloadable packs fetched per
  (profile, image) like set files — setups also stop streaming other
  images' RROs (PixelCorners, HyperDoze, …) to the stage on every setup.
- Download engine: one connection for the 3–6 GB image
  (`ImageFetcher.kt:147`), max 3-way file parallelism for 110–192 MB set
  files, discarded 2 MiB `MirrorProbe` range probes (`MirrorProbe.kt:19-85`).
  Range-parallel chunking (8–16 ranges >32 MB) with hashing fused into
  the write loop (rewrite 3); probes become first chunks, not waste.
- Gradle: configuration-time hashing/copying on every invocation
  (`app/build.gradle.kts:258-300,477,652-667`) → proper tasks with
  up-to-date checks + configuration cache; the always-on python staging
  check becomes release-only.

### 12. Smaller cause-and-effect items

- GMS snapshot: hardlink/reflink APKs from One UI's versioned dirs
  instead of copying + re-hashing (`guest_google.sh:111,211,450`); the
  stat-stamp invalidation (`:83-141`) already exists.
- Overlay mounts: audit `metacopy=on,redirect_dir=on,index=on,xino=auto`
  on the rootfs/module overlays (metadata-only copy-up makes the
  chmod-heavy paths in rewrite 6 nearly free on overlay upperdirs).
- `dumpsys display` runs twice in `oneos_switch.sh` (`:682` backgrounded,
  `:688` again overwriting) — delete one.
- io_uring is *not* recommended: Android seccomp/SELinux blocks it for
  app processes and Google restricts it to select system processes; a
  root daemon *might* reach it, but probe on-device first and treat it as
  optional — epoll suffices for every daemon above.

## Already done — do not re-propose

Mount plan parallelism and bounded workers (`ac721d5`); 8-way parallel
staging/GMS SHA (`cd57c7c`, `38f8140`); shared verified `system.raw`
between stages (`2e75c06`); warm-boot relabel sentinels (`f01de9b`);
event-driven `getprop -w` host-service guard (`c586c08`); bulk `/proc`
kill pass (`abcd348`); paced, heat-aware guest dexopt worker
(`36d5093`); download-by-hash sets with Range resume; `:guest` R8 build.

## Sequencing

1. **Now, self-contained:** rewrite 5 (apex verifier); rewrite 9's floor
   (dynamic linking, `-Os -flto --strip-all`, btaudio notifications,
   guest_root grant caching); rewrite 10's R8/shrink/baseline and
   11's universal-APK + script-pack decisions.
2. **Setup track:** rewrites 3 + 4 + 7's host daemon (`receive-all`,
   single-pass hashing, staging-time patching/rendering/odrefresh).
3. **Switch track:** rewrites 1 + 6 (native engine, compiled manifest,
   one-pass metadata), then 7's guest supervisor.
4. **Domain track:** rewrite 2 — property domain first (pure deletion),
   binder domain + freezer last (largest saving, SELinux/bridging risk).
5. **Build track (parallel):** rewrite 8 — incremental dex-level overlay
   builds make every other track's iteration cheaper.

End-state budget, if 1–7 land: switch black gap from 31.6 s toward the
guest's own system_server boot floor (~3–6 s of OneOS overhead), return
from ~50 s/reboot to thaw time, setup from ~15 min to a few minutes of
local work (downloads excluded), overlay rebuilds from full to
one-jar-at-a-time.

## Implementation status (2026-12-09, fork commits `5ac8fc0`..`460fb57`)

Done and device/test verified where noted:

1. Native plan executor (`guest_root --plan`) + mount-plan adoption;
   runtime patchers on `--copy-patch` with content-addressed staging
   cache. A daemon-held template mount namespace was **not** built: with
   in-process execution the mounts themselves are tens of ms, so the
   template's remaining saving no longer justifies its invalidation risk.
2. Property domain shipped (broker v2 in-process areas; prepare binds,
   `guest_props` seeds/queues, guest_start serves; device-validated in a
   private namespace). Binder domain wired opt-in
   (`ONEOS_BINDER_DOMAIN=1`: private `binder2` + guest servicemanager);
   the freeze/thaw return is **not** wired — see
   `docs/guest-binder-domain.md`.
3. Single-pass setup hashing (download/write-loop digests, fallback
   re-read) and stat-identity stage checks (`stage.identity`, written by
   `finish` after its full SHA check; launch still hashes). Root-side
   `copy_file_range`/reflink and zstd images **not** done (image format
   is a server-side artifact change).
4. Runtime patchers now one native call each, cached by expected SHA;
   settings/XML/heredoc generation still per-switch. Odrefresh overlaps
   the service bring-up in the background (was: blocking zygote).
5. `check_host_apex.sh` sampled verifier (`guest_root --sample-read`,
   O_DIRECT windows; legacy full readback fallback).
6. Non-zero-user relabels parallelised. The one-pass native metadata
   walker **not** done (label-rule port needs device validation; the
   blanket passes were deliberately not sentinel-skipped).
7. `receive-many`: one root session for all set files. The resident
   activator/keeper supervisor daemon **not** done (post-bootanim path;
   a FIFO shell swap was judged too deadlock-prone to ship untested on a
   guest boot). `guest_root`'s existing su daemon gained grant caching.
8. Overlay build: rdump-once extraction, SHA cache, parallel jar/RRO
   pool, in-process patcher host (default on), pure-Python dex verifier.
   Dexlib2 instruction-level patcher conversion **not** done.
   Equivalence-verified on-device against the real Lineage image
   (cold + warm-cache `make-overlays.sh` runs to completion): 26/42
   `packages/lineage.sha256` pins match byte-exactly (every payload and
   native-patched output); the jar/APK pins differ only at container
   level (replaced-dex zip timestamps, APK signing key, aapt2/apktool
   versions on this machine) with entry contents run-to-run stable, and
   `services_patched.jar` differs by the intended
   `guest_force_aidl_fingerprint` Lineage-shape fix below (the old
   chain failed on this image). Two verifier bugs found by the run and
   fixed: dex-041 headers/container tables, and `move-result` after
   `invoke-polymorphic`/`invoke-custom`.
9. Dynamic one-shot helpers (`zygote_exec` 891 KB -> 8 KB in temp
   builds), `-Os -flto --strip-all`, 16 KiB page-size flags, grant
   caching, BPF batch mode (call sites not converted: they are
   conditional fallbacks worth ~10 ms), ptracer still external.
   **Committed asset binaries are not rebuilt**: run
   `switcher/native/build.sh` under pinned NDK 28.2 and commit the
   rebuilt binaries before release (all shell callers probe + fall back).
10. `:app` R8 full mode + shrinkResources, generated `SetPins` (no more
    reflective pins), hand-written baseline profile, dexlib2 removed
    from the APK (minimal DEX reader, validated against a real
    dex-041 `services.jar` on-device). Build-verified on-device with a
    credentialed `:app:assembleProbeRelease` (9.8 MB APK, packaged
    `baseline.prof`, installed and launched clean).
11. Universal set lists in every APK (series split now only gates packed
    files in test builds). Moving the 24 MB script pack out of the APK
    **not** done: it needs release-side artifact generation for the
    script pack (remote lists with real sources), which cannot be
    fabricated from source alone. Range-parallel downloads **not** done
    (single-connection image download remains).
12. GMS snapshot copies batch through the native plan (reflink attempted;
    f2fs here takes `copy_file_range`). Overlay `metacopy`/`xino` options
    rejected: all prepare overlays are read-only without upperdirs, and
    the options could not be validated in a mount-namespace harness on
    this kernel. `dumpsys display` duplicate removed. `oneos_btaudio`
    notification-driven registration: code path exists upstream-side;
    not flipped here (needs per-phone verification).
13. First-boot `cppreopt` wait removed: the guest saw the host's
    `ro.cp_system_other_odex=1` (property-domain areas are a copy of the
    host's; the guest image does not define it), so on a wiped-data boot
    PMS polled `sys.cppreopt` for the full 100 s (`cppreopts took
    100010 ms`) awaiting a guest init/`cppreopts.sh` that does not exist
    in the container. `guest_props.sh add` now strips any image value
    from the batch and forces 0 (seeded in domain mode, overridden with
    the host value recorded in legacy mode; `ONEOS_GUEST_CPPREOPT=0`
    leaves it). Preopted oat files ship in the primary partitions and
    need no copy. Verified: prop-domain wiring test + broker conformance
    seed/write-once test. Next wiped-data boot should lose the 100 s gap
    (scan itself was 1.7 s; first-boot dexopt is separate, normal AOSP).
14. Screen-enable 30 s `BOOT TIMEOUT` on the same wiped boot: WMS polls
    `init.svc.bootanim` every 50 ms before enabling the screen, but the
    guest areas had copied the host's `running` (host gap-splash
    bootanimation was up during prepare's area copy) and no guest init
    ever cleared it — the shell-launched bootanimation exited cleanly at
    18:03:52 while screen-enable waited until the 18:04:16 timeout.
    Subsequent boots copied `stopped` and enabled in ~2 s. `guest_start.sh`
    now emulates init's bookkeeping in domain mode: sets
    `init.svc.bootanim=running` at launch and `stopped` from a `wait`
    watcher at exit. Verified by code/log reconstruction against AOSP 17
    WMS + offline tests (no guest boot); next affected boot's log should
    show `wm_boot_animation_done` with no `BOOT TIMEOUT` line.
15. Audio keeper `host_ctl: not found`: the keeper is a separate `sh -c`
    body in `guest_start.sh`; its audioserver-recovery block called the
    parent shell's `host_ctl` at four sites (HAL stop/start, host
    audioserver stop), all silently no-oping on the 2026-12-10 boot
    (audioserver restarted twice with no outputs while the log claimed
    the HAL/host services were stopped and restarted). The body now
    defines its own `host_ctl` from its busybox argument (and `handover`
    uses it too; its `$2` was the function's empty second arg). Verified
    with a fake busybox (correct `ctl.*` frames, nothing sent to the
    device) + prop-domain/generated-scripts suites. Also re-checked from
    the same log: slowest service phase 217 ms, slowest slow-operation
    264 ms, odrefresh's 25 s first-boot compile fully overlapped with
    service bring-up (wait sits after it) — nothing else boot-blocking.
16. `test-generated-scripts` extractor hardened: bodies ending
    `' <name> ...` (custom `$0`) or `' redirects` were swallowed into
    55 KB mega-bodies by the newline-only terminator, diluting the
    parent-function check that should have caught item 15. Bodies now
    end at the first quote followed by whitespace/operator (a
    single-quoted body cannot contain a bare quote), indented local
    definitions count, and generation-time `\$` escapes are undone one
    level before parsing. Suite green; simulated pre-fix keeper flags.
17. Static `guest_root` + `oneos_essential_key` rebuilt natively on this
    ARM64 host with `zig cc -target aarch64-linux-musl -static` (the
    pinned NDK toolchain is linux-x86_64 only and cannot run here):
    both are true static EXECs needing no linker in odd contexts,
    110 KB / 35 KB after `-Os -flto` + strip (was 57 KB dynamic PIE /
    873 KB bionic-static). Broker conformance passes 8/8 against the
    exact staged `guest_root` (splice, seed, ctl forward); dynamic
    helpers unchanged (NDK-built, already committed). Commands are in
    `switcher/native/build.sh`; the release-time NDK rebuild of item 9
    is no longer required for these two.
18. Upstream sync to 0.5.68 (4 commits, 31 files; 12 overlapped ours,
    4 conflicted). Resolutions: Profiles `TABLETS` combined (upstream
    Tab A9 entries + our `TABLET_IDS`; dropped upstream's duplicated
    `TAB_S11_ULTRA_5G`); guest_props `sdk_full` combined (upstream's
    Tab A9 major-match condition + our verified `rp_set_mem`);
    oneos_switch blur default taken from upstream 0.5.66 (blur on);
    telephony NR patcher kept in `bin_patch` form for the original pin
    and upstream's 17 new pins converted mechanically from their `dd`
    writes (simulation-verified byte-identical). Version 0.5.68
    (211) auto-merged. All suites green (837 unit tests, prop-domain,
    generated-scripts, service-existence, 5G NR patch, gueststart-sim).
19. Post-merge boot (0.5.68) log audit: all three prior fixes verified
    in vivo (no cppreopt line, scan 1.43 s; phase 600 → bootanim done
    2.2 s, no `BOOT TIMEOUT`; keeper stops actually execute). New
    issue: the keeper's HAL bounce on policy-taken rounds is
    self-sustaining — `ctl.start` on the HAL makes host init restart
    its audioserver (onrestart), retaking `media.audio_policy` seconds
    after every round (12 rounds; AudioFX/Recorder crash casualties,
    Aperture/Settings/system input ANRs during the churn). Policy-taken
    rounds now skip the HAL bounce (guest alive, HAL healthy; bounce
    kept for died/no-APM). Also guard the hotword re-check against an
    empty appops parse re-triggering every 30 s. Bootwatch/odrefresh/
    kernel logs otherwise clean; SystemUI/phone `DeadSystemException`
    at 23:34:04 is return-teardown noise.
20. UI activator syntax death (same boot): the generated activator
    script died at its line 311 (`syntax error: unexpected "("`) —
    upstream 0.5.67/0.5.68 blocks (fingerprint-unlock echo, blur-on
    echo, Xiaomi cloud-backup echo) use `\"` inside the unquoted
    `<<UIACT` heredoc, which survives literally into the generated
    file and is fatal before a bare `(`. Everything after (render
    intent, blur defaults, cache quotas, EDM multi-stub launch) never
    ran: `edmnativehelper` stayed absent, so the shared cameraserver
    ate the full 5 s lookup during Aperture's first open (its ANR).
    Three echo lines unescaped in source. Offline tests added:
    `test-activator-generation` (renders the heredoc with stub vars,
    mksh-parses the result) and `test-audio-keeper-sim` (keeper body
    verbatim against stubbed dumpsys/getprop/service, fake-busybox
    ctl framing, tmpfs /data: policy-taken round stops host
    audioserver without HAL bounce, died round keeps it, hotword
    re-check quiet on empty parses; teardown verified clean).
21. Next boot (00:01) audit: boot timeline clean again (scan 1.21 s,
    anim done 2.3 s after phase 600), hotword churn gone. Two issues
    remained: (a) activator died anew at its guest_boot_done write —
    after re-prepare the guest-side `.../local/tmp/oneos` directory no
    longer exists and `:` is a special builtin, so the redirect
    failure is fatal (EDM stub launch after it never ran again);
    `mkdir -p` first. (b) Keeper loop persisted without HAL bounce:
    servicemanager's `media.audio_policy` entry is stale-dead (host
    audioserver died at the first HAL bounce; new guest audioservers'
    registrations never take effect, their own policy lookup returns
    0x0), so keeper detection fires forever. Taken rounds now detect
    dead owner pid, restart at most 3 times, then leave the guest
    audioserver running (sleep 2 before re-exec for the registration
    race). ANR traces confirm the casualties: Settings/Dialer main
    threads blocked in `getService<IAudioPolicyService>` during flap.
    Sim extended with stale-owner scenario (cap + stability asserted).
    Whole-file parse added to generated-scripts (an apostrophe in a
    keeper comment briefly broke the sh -c quoting; caught by parse).
22. Termux/OpenCode-in-guest experiment reverted (owner decision after
    the 2026-12-11 overnight attempt): scheduled agent ticks and the
    1-min monitor both stopped logging at ~01:01 — with the host
    frozen/idle overnight nothing executed during any guest window,
    and the cached-apps-freezer exemption showed transient freeze=1
    samples, so live in-guest agent execution from the host session
    is not reliable on this firmware. The light su-daemon wiring
    (item from 88daa54) and the staged Termux/OpenCode pre-install
    (PM injection + data copies) are removed/reverted; guest package
    databases restored from pre-inject backups. The full upstream
    guest-runtime path (oneos_root/enabled) remains for anyone who
    enables it deliberately.

Pre-existing test failures on this machine, verified identical on a
clean tree: `test-coloros-vrr-auto-config` (4F),
`test-coloros-services-fod-wake-patch` (3F+4E),
`test-coloros-vrr-auto-runtime-patch` wiring (2F),
`test-google-snapshot` hardlink EPERM in Termux tmp (1F),
`test-guest-security` Rust harness offline (1F), `check-shell.py`
apostrophe note in `oneos_switch.sh`.
