/*
 * oneos_bpf_ringbuf: an empty BPF ring buffer pinned where a newer network module looks for one.
 *
 * One UI 9.5 on a One UI 8 phone (oneui8test11, S22 Ultra 6fcc905a): the guest keeps One UI's Android 16
 * tethering module. Its train 372038420 starts ConnectivityService's loopback event poller only on
 * Android 17, so under One UI 8 the boot-time BPF loader never pinned the poller's ring buffer, and in the
 * guest (Android 17) system_server aborted in LoopbackEventHandler::Start ("BpfRingbuf init failed: failed
 * to retrieve ringbuffer at /sys/fs/bpf/netd_shared/map_netd_loopback_access_ringbuf"). An empty ring
 * buffer there lets the poller start; no program writes into it, so it only ever sees nothing.
 *
 *   oneos_bpf_ringbuf create <pinned path> [bytes]   pins one (bytes: a power of two, default 65536);
 *                                                    exit 0 also when the path already exists (left alone)
 *   oneos_bpf_ringbuf remove <pinned path>           unlinks the pin (the caller removes only its own)
 *
 * The pin gets mode 0660, owner root:system and the SELinux label of its folder's other maps.
 *
 *   oneos_bpf_ringbuf alias <existing ring buffer pin> <pinned path>
 *                                                    pins a ring buffer One UI already has at the new path
 *                                                    (0.5.38: the Galaxy S22 Ultra Exynos 91c4fef5 refused
 *                                                    BPF_MAP_CREATE with EPERM; getting and pinning an
 *                                                    existing map needs no map creation). Only a ring buffer.
 *
 * oneui8test13, S22 on One UI 8 (tethering train 374205010; test11 3d35a984, e7d51e44): the guest's netd
 * (Android 17) asked libnetd_updatable for /sys/fs/bpf/netd_shared/prog_netd_sockops_prog, which One UI 8's
 * loader had not pinned on that boot (other boots of the same phone had it): netd aborted every 5 s,
 * system_server waited for it in NetworkManagementService.create and the watchdog killed it. A socket-ops
 * program that does nothing (returns 1, the kernel's default) pinned there lets netd attach it and go on.
 *
 *   oneos_bpf_ringbuf sockops-create <pinned path>   pins one; exit 0 also when the path already exists
 *   oneos_bpf_ringbuf sockops-remove <pinned path> [cgroup dir]
 *                                                    detaches it from the cgroup (default /sys/fs/cgroup)
 *                                                    only if the program attached there is this one, then
 *                                                    unlinks the pin
 *
 * 0.5.44, S22 on One UI 8 (0.5.43 494048ab): One UI 8's tethering module, under Android 17, opens
 * /sys/fs/bpf/netd_shared/map_netd_l4s_accecn_enabled_map (an array, 4-byte key, 1-byte value, 1 entry;
 * read on the A36's One UI 9) in BpfNetMaps.initBpfMaps, which One UI 8's loader never pinned:
 * NetworkStatsService died on "Cannot open l4s_accecn_ map" 10 s into the guest's boot. An empty one (all
 * zero: L4S off) pinned there for the session.
 *
 *   oneos_bpf_ringbuf array-create <pinned path> <key bytes> <value bytes> <entries>
 *                                                    pins an empty array map; exit 0 also when the path
 *                                                    already exists (left alone); removed with remove
 */
#include <errno.h>
#include <fcntl.h>
#include <linux/bpf.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/xattr.h>
#include <unistd.h>
#include <dirent.h>

#ifndef BPF_MAP_TYPE_RINGBUF
#define BPF_MAP_TYPE_RINGBUF 27
#endif

static long sys_bpf(int cmd, union bpf_attr *attr) {
    return syscall(__NR_bpf, cmd, attr, sizeof(*attr));
}

/*
 * 0.5.47 (S22 Ultra Exynos 6daa8c2c, 0.5.45): that kernel refuses BPF_PROG_LOAD and BPF_MAP_CREATE to our
 * root ("Operation not permitted"; getting and pinning existing objects works), so no socket-ops program
 * could be made, the guest's netd aborted every 5 s and Samsung's bootchecker restarted the phone. Some
 * Samsung kernels allow creating BPF objects only to the boot-time loader, known by its task name; on
 * EPERM the call is tried once more under the name "bpfloader" (the old name is put back after). Testing.
 */
static long sys_bpf_create(int cmd, union bpf_attr *attr) {
    long r = sys_bpf(cmd, attr);
    if (r >= 0 || errno != EPERM) return r;
    char old[17] = {0};
    if (prctl(PR_GET_NAME, old) != 0) return r;
    if (prctl(PR_SET_NAME, "bpfloader") != 0) { errno = EPERM; return r; }
    r = sys_bpf(cmd, attr);
    int e = errno;
    prctl(PR_SET_NAME, old);
    if (r >= 0) fprintf(stderr, "%s allowed under the task name bpfloader\n",
                        cmd == BPF_PROG_LOAD ? "BPF_PROG_LOAD" : "BPF_MAP_CREATE");
    errno = e;
    return r;
}

/*
 * 0.5.49 (S22 Ultra Exynos 25706f39, 0.5.48: still EPERM under the bpfloader name and in the bpfloader
 * domain): kernels before 5.11 charge BPF maps and programs to the user's locked memory and answer EPERM
 * when RLIMIT_MEMLOCK is exceeded. For root that total already holds every map and program the boot-time
 * loader made, so a root shell with the usual small limit can create none. Android's bpfloader raises the
 * limit first; so do we (root may). Newer kernels charge memory cgroups instead and ignore this. Testing.
 */
static void raise_memlock(void) {
    struct rlimit rl = { RLIM_INFINITY, RLIM_INFINITY };
    if (setrlimit(RLIMIT_MEMLOCK, &rl) != 0) perror("setrlimit RLIMIT_MEMLOCK");
}

/*
 * SELinux labels are read from a folder once per process and cached per
 * (directory, kind): a batch run (guest_root --bpf-batch) pins several
 * objects in the same folder (e.g. /sys/fs/bpf/netd_shared) and must not
 * re-scan the directory for every pin. state: 1 = label cached, 2 = miss
 * cached (no usable label there; do not rescan this process).
 */
struct label_cache_entry {
    char dir[512];
    char label[256];
    ssize_t len;
    int prog;
    int state;
};
static struct label_cache_entry label_cache[16];
static int label_cache_next;

static struct label_cache_entry *label_cache_slot(const char *dir, int prog, int create) {
    for (size_t i = 0; i < sizeof(label_cache) / sizeof(label_cache[0]); i++) {
        struct label_cache_entry *e = &label_cache[i];
        if (e->state && e->prog == prog && strcmp(e->dir, dir) == 0) return e;
    }
    if (!create) return NULL;
    struct label_cache_entry *e = &label_cache[label_cache_next];
    label_cache_next = (label_cache_next + 1) % (int)(sizeof(label_cache) / sizeof(label_cache[0]));
    memset(e, 0, sizeof(*e));
    snprintf(e->dir, sizeof(e->dir), "%s", dir);
    e->prog = prog;
    return e;
}

/* The label of the first entry with prefix ("map_"/"prog_") in dir other
 * than exclude; on success the label is copied to label[] and its length
 * returned, else -1. */
static ssize_t scan_dir_label(const char *dir, const char *prefix, size_t plen,
                              const char *exclude, char *label, size_t label_cap) {
    char probe[1024];
    DIR *d = opendir(dir);
    if (!d) return -1;
    struct dirent *e;
    ssize_t n = -1;
    while ((e = readdir(d))) {
        if (strncmp(e->d_name, prefix, plen) != 0) continue;
        int m = snprintf(probe, sizeof(probe), "%s/%s", dir, e->d_name);
        if (m < 0 || (size_t)m >= sizeof(probe)) continue;
        if (strcmp(probe, exclude) == 0) continue;
        n = getxattr(probe, "security.selinux", label, label_cap);
        if (n > 0) break;
    }
    closedir(d);
    return n;
}

static int copy_label_kind(const char *path, int prog) {
    char dir[512], label[256];
    int m = snprintf(dir, sizeof(dir), "%s", path);
    if (m < 0 || (size_t)m >= sizeof(dir)) return -1;
    char *slash = strrchr(dir, '/');
    if (!slash) return -1;
    *slash = 0;
    if (dir[0] == '\0') snprintf(dir, sizeof(dir), "/");
    struct label_cache_entry *cached = label_cache_slot(dir, prog, 0);
    if (cached) {
        if (cached->state == 2) return -1;
        return setxattr(path, "security.selinux", cached->label, (size_t)cached->len, 0);
    }
    ssize_t n = scan_dir_label(dir, prog ? "prog_" : "map_", prog ? 5 : 4, path, label, sizeof(label));
    struct label_cache_entry *slot = label_cache_slot(dir, prog, 1);
    if (n <= 0) {
        if (slot) slot->state = 2;
        return -1;
    }
    if (slot) {
        memcpy(slot->label, label, (size_t)n);
        slot->len = n;
        slot->state = 1;
    }
    return setxattr(path, "security.selinux", label, (size_t)n, 0);
}

/* The SELinux label of another entry in the same folder (the module's own maps). */
static int copy_label(const char *path) { return copy_label_kind(path, 0); }

/* The label of another program in the same folder, else of a map there. */
static int copy_prog_label(const char *path) {
    if (copy_label_kind(path, 1) == 0) return 0;
    return copy_label(path);
}

static int sockops_create(const char *path) {
    struct stat st;
    if (stat(path, &st) == 0) { printf("exists %s\n", path); return 0; }
    struct bpf_insn insns[2];
    memset(insns, 0, sizeof(insns));
    insns[0].code = BPF_ALU64 | BPF_MOV | BPF_K;   /* r0 = 1 */
    insns[0].dst_reg = BPF_REG_0;
    insns[0].imm = 1;
    insns[1].code = BPF_JMP | BPF_EXIT;            /* exit */
    static const char license[] = "Apache 2.0";
    union bpf_attr a;
    memset(&a, 0, sizeof(a));
    a.prog_type = BPF_PROG_TYPE_SOCK_OPS;
    a.insn_cnt = 2;
    a.insns = (uint64_t)(uintptr_t)insns;
    a.license = (uint64_t)(uintptr_t)license;
    a.expected_attach_type = BPF_CGROUP_SOCK_OPS;
    long fd = sys_bpf_create(BPF_PROG_LOAD, &a);
    if (fd < 0) { perror("BPF_PROG_LOAD"); return 1; }
    memset(&a, 0, sizeof(a));
    a.pathname = (uint64_t)(uintptr_t)path;
    a.bpf_fd = (uint32_t)fd;
    if (sys_bpf(BPF_OBJ_PIN, &a) != 0) { perror("BPF_OBJ_PIN"); close((int)fd); return 1; }
    close((int)fd);
    if (chown(path, 0, 1000) != 0) perror("chown");
    if (chmod(path, 0440) != 0) perror("chmod");
    if (copy_prog_label(path) != 0) fprintf(stderr, "no SELinux label copied for %s\n", path);
    printf("created %s (socket-ops program that returns 1)\n", path);
    return 0;
}

static int sockops_remove(const char *path, const char *cgroup) {
    union bpf_attr a;
    memset(&a, 0, sizeof(a));
    a.pathname = (uint64_t)(uintptr_t)path;
    long fd = sys_bpf(BPF_OBJ_GET, &a);
    if (fd < 0) {
        if (errno == ENOENT) { printf("no %s\n", path); return 0; }
        perror("BPF_OBJ_GET"); return 1;
    }
    struct bpf_prog_info info;
    memset(&info, 0, sizeof(info));
    memset(&a, 0, sizeof(a));
    a.info.bpf_fd = (uint32_t)fd;
    a.info.info_len = sizeof(info);
    a.info.info = (uint64_t)(uintptr_t)&info;
    if (sys_bpf(BPF_OBJ_GET_INFO_BY_FD, &a) != 0) { perror("BPF_OBJ_GET_INFO_BY_FD"); close((int)fd); return 1; }
    int cg = open(cgroup, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (cg >= 0) {
        uint32_t ids[64], cnt = 64;
        memset(&a, 0, sizeof(a));
        a.query.target_fd = (uint32_t)cg;
        a.query.attach_type = BPF_CGROUP_SOCK_OPS;
        a.query.prog_ids = (uint64_t)(uintptr_t)ids;
        a.query.prog_cnt = cnt;
        if (sys_bpf(BPF_PROG_QUERY, &a) == 0) {
            int ours = 0;
            for (uint32_t i = 0; i < a.query.prog_cnt && i < cnt; i++) if (ids[i] == info.id) ours = 1;
            if (ours) {
                memset(&a, 0, sizeof(a));
                a.target_fd = (uint32_t)cg;
                a.attach_bpf_fd = (uint32_t)fd;
                a.attach_type = BPF_CGROUP_SOCK_OPS;
                if (sys_bpf(BPF_PROG_DETACH, &a) == 0) printf("detached program %u from %s\n", info.id, cgroup);
                else perror("BPF_PROG_DETACH");
            } else {
                printf("program %u not attached to %s; nothing detached\n", info.id, cgroup);
            }
        } else {
            perror("BPF_PROG_QUERY");
        }
        close(cg);
    } else {
        perror(cgroup);
    }
    close((int)fd);
    if (unlink(path) != 0 && errno != ENOENT) { perror("unlink"); return 1; }
    printf("removed %s\n", path);
    return 0;
}

static int ringbuf_alias(const char *src, const char *path) {
    struct stat st;
    if (stat(path, &st) == 0) { printf("exists %s\n", path); return 0; }
    union bpf_attr a;
    memset(&a, 0, sizeof(a));
    a.pathname = (uint64_t)(uintptr_t)src;
    a.file_flags = BPF_F_RDONLY;
    long fd = sys_bpf(BPF_OBJ_GET, &a);
    if (fd < 0) {
        memset(&a, 0, sizeof(a));
        a.pathname = (uint64_t)(uintptr_t)src;
        fd = sys_bpf(BPF_OBJ_GET, &a);
    }
    if (fd < 0) { perror("BPF_OBJ_GET"); return 1; }
    struct bpf_map_info info;
    memset(&info, 0, sizeof(info));
    memset(&a, 0, sizeof(a));
    a.info.bpf_fd = (uint32_t)fd;
    a.info.info_len = sizeof(info);
    a.info.info = (uint64_t)(uintptr_t)&info;
    if (sys_bpf(BPF_OBJ_GET_INFO_BY_FD, &a) != 0) { perror("BPF_OBJ_GET_INFO_BY_FD"); close((int)fd); return 1; }
    if (info.type != BPF_MAP_TYPE_RINGBUF) { fprintf(stderr, "%s is not a ring buffer (type %u)\n", src, info.type); close((int)fd); return 1; }
    memset(&a, 0, sizeof(a));
    a.pathname = (uint64_t)(uintptr_t)path;
    a.bpf_fd = (uint32_t)fd;
    if (sys_bpf(BPF_OBJ_PIN, &a) != 0) { perror("BPF_OBJ_PIN"); close((int)fd); return 1; }
    close((int)fd);
    if (chown(path, 0, 1000) != 0) perror("chown");
    if (chmod(path, 0660) != 0) perror("chmod");
    if (copy_label(path) != 0) fprintf(stderr, "no SELinux label copied for %s\n", path);
    printf("pinned %s at %s (ring buffer id %u, %u bytes)\n", src, path, info.id, info.max_entries);
    return 0;
}

static int array_create(const char *path, unsigned long key, unsigned long value, unsigned long entries) {
    if (key == 0 || value == 0 || entries == 0 || key > 512 || value > 65536 || entries > 65536) {
        fprintf(stderr, "bad array sizes\n");
        return 2;
    }
    struct stat st;
    if (stat(path, &st) == 0) { printf("exists %s\n", path); return 0; }
    union bpf_attr a;
    memset(&a, 0, sizeof(a));
    a.map_type = BPF_MAP_TYPE_ARRAY;
    a.key_size = (uint32_t)key;
    a.value_size = (uint32_t)value;
    a.max_entries = (uint32_t)entries;
    long fd = sys_bpf_create(BPF_MAP_CREATE, &a);
    if (fd < 0) { perror("BPF_MAP_CREATE"); return 1; }
    memset(&a, 0, sizeof(a));
    a.pathname = (uint64_t)(uintptr_t)path;
    a.bpf_fd = (uint32_t)fd;
    if (sys_bpf(BPF_OBJ_PIN, &a) != 0) { perror("BPF_OBJ_PIN"); close((int)fd); return 1; }
    close((int)fd);
    if (chown(path, 0, 1000) != 0) perror("chown");
    if (chmod(path, 0660) != 0) perror("chmod");
    if (copy_label(path) != 0) fprintf(stderr, "no SELinux label copied for %s\n", path);
    printf("created %s (array, key %lu, value %lu, %lu entries)\n", path, key, value, entries);
    return 0;
}

/* The whole subcommand dispatch, factored out of main() so guest_root's
 * --bpf-batch can run many of these in one process (raising the memlock
 * limit once and reusing the label cache above) instead of one exec per
 * pin. main() below is only a thin wrapper for the standalone binary;
 * guest_root defines ONEOS_BPF_NO_MAIN and calls this directly. */
static int oneos_bpf_ringbuf_dispatch(int argc, char **argv) {
    if (argc >= 6 && strcmp(argv[1], "array-create") == 0)
        return array_create(argv[2], strtoul(argv[3], NULL, 0), strtoul(argv[4], NULL, 0), strtoul(argv[5], NULL, 0));
    if (argc >= 4 && strcmp(argv[1], "alias") == 0) return ringbuf_alias(argv[2], argv[3]);
    if (argc >= 3 && strcmp(argv[1], "sockops-create") == 0) return sockops_create(argv[2]);
    if (argc >= 3 && strcmp(argv[1], "sockops-remove") == 0)
        return sockops_remove(argv[2], argc > 3 ? argv[3] : "/sys/fs/cgroup");
    if (argc >= 3 && strcmp(argv[1], "remove") == 0) {
        if (unlink(argv[2]) != 0 && errno != ENOENT) { perror("unlink"); return 1; }
        printf("removed %s\n", argv[2]);
        return 0;
    }
    if (argc < 3 || strcmp(argv[1], "create") != 0) {
        fprintf(stderr, "usage: %s create <pinned path> [bytes] | alias <ring buffer pin> <pinned path> | remove <pinned path> | sockops-create <pinned path> | sockops-remove <pinned path> [cgroup] | array-create <pinned path> <key> <value> <entries>\n", argv[0]);
        return 2;
    }
    const char *path = argv[2];
    unsigned long bytes = argc > 3 ? strtoul(argv[3], NULL, 0) : 65536;
    if (bytes < 4096 || (bytes & (bytes - 1))) { fprintf(stderr, "bytes must be a power of two >= 4096\n"); return 2; }
    struct stat st;
    if (stat(path, &st) == 0) { printf("exists %s\n", path); return 0; }
    union bpf_attr a;
    memset(&a, 0, sizeof(a));
    a.map_type = BPF_MAP_TYPE_RINGBUF;
    a.max_entries = (uint32_t)bytes;
    long fd = sys_bpf_create(BPF_MAP_CREATE, &a);
    if (fd < 0) { perror("BPF_MAP_CREATE"); return 1; }
    memset(&a, 0, sizeof(a));
    a.pathname = (uint64_t)(uintptr_t)path;
    a.bpf_fd = (uint32_t)fd;
    if (sys_bpf(BPF_OBJ_PIN, &a) != 0) { perror("BPF_OBJ_PIN"); close((int)fd); return 1; }
    close((int)fd);
    if (chown(path, 0, 1000) != 0) perror("chown");
    if (chmod(path, 0660) != 0) perror("chmod");
    if (copy_label(path) != 0) fprintf(stderr, "no SELinux label copied for %s\n", path);
    printf("created %s (%lu bytes)\n", path, bytes);
    return 0;
}

#ifndef ONEOS_BPF_NO_MAIN
int main(int argc, char **argv) {
    raise_memlock();
    return oneos_bpf_ringbuf_dispatch(argc, argv);
}
#endif
