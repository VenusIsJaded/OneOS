/*
 * property_broker: serve a private property domain for the guest, writing
 * the property areas directly in-process (no resetprop per write).
 *
 *   property_broker <socket> <area_dir> [forward_socket|-] [contexts_file ...]
 *   property_broker --seed <area_dir> <key=value-file> [contexts_file ...]
 *
 * The guest shares One UI's property store and its property service (init),
 * which is why guest_props.sh has to copy, override and restore properties.
 * If the guest namespace maps a private copy of /dev/__properties__ and
 * connects to this service instead (its socket bound over
 * /dev/socket/property_service in the namespace only), its writes stay in
 * the guest's copy: nothing to restore on return.
 *
 * Wire protocol (unchanged): u32 cmd (PROP_MSG_SETPROP2 = 0x00020001), u32
 * name length, name, u32 value length, value; the service answers one u32,
 * 0 for success. Name lengths up to 255 and value lengths up to 4096 are
 * accepted (long ro.* values). Names are validated to [a-zA-Z0-9_.-] with
 * non-empty dot components.
 *
 * Area files are bionic prop_area files (libc/system_properties), one per
 * SELinux context, implemented here to that exact on-disk layout so the
 * phone's own readers (__system_property_get, getprop) read them:
 *   header 128 B: bytes_used u32 @0, serial u32 @4, magic 0x504f5250 @8,
 *   version 0xfc6ed0ab @12, reserved[28]. Data starts at base+128; the
 *   root trie node is at data+0 and the dirty-backup area (one
 *   PROP_VALUE_MAX block) right after it, so a fresh area starts with
 *   bytes_used = 20 (root node) + 92 = 112.
 * Name->area resolution: an existing prop in any loaded area wins; else the
 * contexts files ("<name> <context>" AOSP property_contexts lines, or the
 * "<name> <type> <context>" spelling: names ending ".*" or "." are prefixes,
 * "*" matches everything, anything else (or an "exact" token) is exact;
 * exact wins, then the longest matching prefix); else
 * u:object_r:default_prop:s0. A missing area file for the resolved context
 * is created fresh (128 KiB, mode 0444 root:root — the reader checks in
 * map_fd_ro require uid/gid 0 and no group/other write, so creation must
 * run as root), as is a missing properties_serial file at startup.
 *
 * Write rules mirror init/SystemProperties: ro.* props are write-once (any
 * re-set is refused); updates of existing props are limited to <92-byte
 * values and use the dirty-backup/serial/futex dance; new long (>=92) values
 * are allowed only for ro.* and are stored as long props. ctl.* names are
 * not stored: forwarded verbatim (one stream connection, opened once) to
 * forward_socket when given, else dropped with a one-time log and reply 0.
 * persist.* names are stored as normal area props (documented limitation:
 * v2 does no /data/property writeback).
 *
 * --seed add-or-updates each key=value line bypassing the ro.* rule and,
 * for new ro.* props only, the length limit. An existing long ro.* prop with
 * a different value is a failure (seed files are built from pristine
 * defaults, so this should not happen). Exit is nonzero if any line failed.
 *
 * guest_root.c #includes this file (PROPERTY_BROKER_NO_MAIN) and forwards
 * --prop-broker/--prop-seed here; the standalone binary is built as before.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/un.h>
#include <unistd.h>
#include <dirent.h>
#include <poll.h>

#ifndef FUTEX_WAKE
#define FUTEX_WAKE 1
#endif

#define PB_PROP_MSG_SETPROP 1u /* legacy: fixed 32B name + 92B value, no reply */
#define PB_PROP_MSG_SETPROP2 0x00020001u
#define PB_PROP_VALUE_MAX 92u
#define PB_PA_SIZE (128u * 1024u)
#define PB_HDR_SIZE 128u
#define PB_AREA_MAGIC 0x504f5250u
#define PB_AREA_VERSION 0xfc6ed0abu
#define PB_LONG_FLAG (1u << 16)
#define PB_DEFAULT_CONTEXT "u:object_r:default_prop:s0"
#define PB_SERIAL_CONTEXT "properties_serial"
#define PB_MAX_NAME 255u
#define PB_MAX_VALUE 4096u

struct pb_trie_node {
    uint32_t namelen;
    _Atomic uint32_t prop;
    _Atomic uint32_t left;
    _Atomic uint32_t right;
    _Atomic uint32_t children;
    char name[];
};
struct pb_prop_info {
    _Atomic uint32_t serial;
    union {
        char value[PB_PROP_VALUE_MAX];
        struct {
            char error_message[56];
            uint32_t offset;
        } long_property;
    };
    char name[];
};
_Static_assert(sizeof(struct pb_trie_node) == 20, "prop_trie_node must be 20 bytes");
_Static_assert(sizeof(struct pb_prop_info) == 96, "prop_info must be 96 bytes");

static const char pb_long_legacy_error[] =
    "Must use __system_property_read_callback() to read";

struct pb_area {
    char *name; /* file name in the area dir (the SELinux context) */
    char *path;
    unsigned char *base;
    size_t size;
};
struct pb_rule {
    char *pattern;
    char *context;
    char *prefix; /* NULL for exact rules */
    size_t prefix_len;
    int exact;
};
struct pb_broker {
    char *dir;
    struct pb_area *areas;
    size_t nareas, areas_cap;
    struct pb_rule *rules;
    size_t nrules, rules_cap;
    char *forward_path;
    int forward_fd;
    int ctl_logged;
};

static uint32_t pb_load32(_Atomic uint32_t *p) {
    return atomic_load_explicit(p, memory_order_relaxed);
}
static void pb_store32(_Atomic uint32_t *p, uint32_t v, memory_order mo) {
    atomic_store_explicit(p, v, mo);
}
static uint32_t *pb_bytes_used(struct pb_area *a) {
    return (uint32_t *)(void *)a->base;
}
static _Atomic uint32_t *pb_area_serial(struct pb_area *a) {
    return (_Atomic uint32_t *)(void *)(a->base + 4);
}
static unsigned char *pb_data(struct pb_area *a) { return a->base + PB_HDR_SIZE; }
static struct pb_trie_node *pb_to_node(struct pb_area *a, uint32_t off) {
    if (off == 0 || (uint64_t)off >= (uint64_t)(a->size - PB_HDR_SIZE)) return NULL;
    return (struct pb_trie_node *)(void *)(pb_data(a) + off);
}
static struct pb_prop_info *pb_to_info(struct pb_area *a, uint32_t off) {
    if (off == 0 || (uint64_t)off >= (uint64_t)(a->size - PB_HDR_SIZE)) return NULL;
    return (struct pb_prop_info *)(void *)(pb_data(a) + off);
}
static void pb_futex_wake(_Atomic uint32_t *p) {
    (void)syscall(SYS_futex, p, FUTEX_WAKE, INT32_MAX, NULL, NULL, 0u);
}
static int pb_write_all(int fd, const void *buf, size_t n) {
    const char *p = (const char *)buf;
    while (n > 0) {
        ssize_t r = write(fd, p, n);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) { errno = EIO; return -1; }
        p += r;
        n -= (size_t)r;
    }
    return 0;
}
static int pb_read_full(int fd, void *buf, size_t n) {
    char *p = (char *)buf;
    while (n > 0) {
        ssize_t r = read(fd, p, n);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) return -1;
        p += r;
        n -= (size_t)r;
    }
    return 0;
}
/* pb_read_full with an overall poll deadline: the forward path must not
 * wedge the single-threaded serve loop (and with it every guest
 * property read/write) if the host property service stops answering. */
static int pb_read_full_timed(int fd, void *buf, size_t n, int timeout_ms) {
    char *p = (char *)buf;
    while (n > 0) {
        struct pollfd pfd = { .fd = fd, .events = POLLIN };
        int pr;
        do { pr = poll(&pfd, 1, timeout_ms); } while (pr < 0 && errno == EINTR);
        if (pr <= 0) return -1;
        if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) return -1;
        ssize_t r = read(fd, p, n);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) return -1;
        p += r;
        n -= (size_t)r;
    }
    return 0;
}
static int pb_is_ro(const char *name) { return strncmp(name, "ro.", 3) == 0; }
static int pb_is_ctl(const char *name) { return strncmp(name, "ctl.", 4) == 0; }
static int pb_valid_name(const char *name, size_t len) {
    if (len == 0 || len > PB_MAX_NAME) return 0;
    if (name[0] == '.' || name[len - 1] == '.') return 0;
    for (size_t i = 0; i < len; i++) {
        char c = name[i];
        if (c == '\0') return 0;
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
              (c >= '0' && c <= '9') || c == '_' || c == '.' || c == '-')) return 0;
        if (c == '.' && i + 1 < len && name[i + 1] == '.') return 0;
    }
    return 1;
}
static char *pb_join(const char *dir, const char *name) {
    size_t dn = strlen(dir), nn = strlen(name);
    int slash = dn == 0 || dir[dn - 1] != '/';
    char *p = malloc(dn + (size_t)slash + nn + 1);
    if (!p) return NULL;
    memcpy(p, dir, dn);
    if (slash) p[dn++] = '/';
    memcpy(p + dn, name, nn + 1);
    return p;
}
static struct pb_area *pb_find_area(struct pb_broker *b, const char *name) {
    for (size_t i = 0; i < b->nareas; i++)
        if (!strcmp(b->areas[i].name, name)) return &b->areas[i];
    return NULL;
}
static struct pb_area *pb_append_area(struct pb_broker *b, const char *name,
                                      const char *path, unsigned char *base, size_t size) {
    if (b->nareas == b->areas_cap) {
        size_t next = b->areas_cap ? b->areas_cap * 2 : 16;
        struct pb_area *grown = realloc(b->areas, next * sizeof(*grown));
        if (!grown) return NULL;
        b->areas = grown;
        b->areas_cap = next;
    }
    struct pb_area *a = &b->areas[b->nareas];
    a->name = strdup(name);
    a->path = strdup(path);
    if (!a->name || !a->path) { free(a->name); free(a->path); return NULL; }
    a->base = base;
    a->size = size;
    b->nareas++;
    return a;
}
static void pb_init_fresh_area(unsigned char *base) {
    memset(base, 0, PB_HDR_SIZE + 20 + PB_PROP_VALUE_MAX);
    uint32_t *bytes_used = (uint32_t *)(void *)base;
    _Atomic uint32_t *serial = (_Atomic uint32_t *)(void *)(base + 4);
    uint32_t *magic = (uint32_t *)(void *)(base + 8);
    uint32_t *version = (uint32_t *)(void *)(base + 12);
    *bytes_used = (uint32_t)sizeof(struct pb_trie_node) + PB_PROP_VALUE_MAX; /* 112 */
    pb_store32(serial, 0, memory_order_relaxed);
    *magic = PB_AREA_MAGIC;
    *version = PB_AREA_VERSION;
    /* Root node at data+0 stays all-zero (namelen 0, no links). */
}
static struct pb_area *pb_open_area(struct pb_broker *b, const char *name, const char *path) {
    int fd = open(path, O_RDWR | O_CLOEXEC);
    int restore_mode = 0;
    if (fd < 0 && errno == EACCES) {
        /* A 0444 area we own (created by an earlier non-root seed run; a
         * root broker reopens these directly): borrow owner-write just to
         * map it read/write, then restore 0444 below. */
        struct stat ost;
        if (stat(path, &ost) == 0 && ost.st_uid == geteuid() && chmod(path, 0600) == 0) {
            fd = open(path, O_RDWR | O_CLOEXEC);
            if (fd >= 0) restore_mode = 1;
        }
    }
    if (fd < 0) {
        fprintf(stderr, "property_broker: %s: %s\n", path, strerror(errno));
        return NULL;
    }
    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size < (off_t)(PB_HDR_SIZE + 112)) {
        fprintf(stderr, "property_broker: %s: bad area file size\n", path);
        close(fd);
        return NULL;
    }
    size_t size = (size_t)st.st_size;
    unsigned char *base = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (restore_mode && base != MAP_FAILED) (void)fchmod(fd, 0444);
    close(fd);
    if (base == MAP_FAILED) {
        fprintf(stderr, "property_broker: %s: mmap: %s\n", path, strerror(errno));
        return NULL;
    }
    uint32_t magic, version, bytes_used;
    memcpy(&magic, base + 8, sizeof(magic));
    memcpy(&version, base + 12, sizeof(version));
    memcpy(&bytes_used, base, sizeof(bytes_used));
    if (magic != PB_AREA_MAGIC || version != PB_AREA_VERSION ||
        bytes_used < (uint32_t)(sizeof(struct pb_trie_node) + PB_PROP_VALUE_MAX) ||
        (uint64_t)bytes_used > (uint64_t)(size - PB_HDR_SIZE)) {
        fprintf(stderr, "property_broker: %s: bad area header\n", path);
        munmap(base, size);
        return NULL;
    }
    struct pb_area *existing = pb_find_area(b, name);
    if (existing) { munmap(base, size); return existing; }
    struct pb_area *a = pb_append_area(b, name, path, base, size);
    if (!a) munmap(base, size);
    return a;
}
static struct pb_area *pb_create_area(struct pb_broker *b, const char *name, const char *path) {
    int fd = open(path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0444);
    if (fd < 0) {
        if (errno == EEXIST) return pb_open_area(b, name, path);
        fprintf(stderr, "property_broker: create %s: %s\n", path, strerror(errno));
        return NULL;
    }
    if (ftruncate(fd, (off_t)PB_PA_SIZE) != 0) {
        fprintf(stderr, "property_broker: %s: ftruncate: %s\n", path, strerror(errno));
        close(fd);
        unlink(path);
        return NULL;
    }
    unsigned char *base = mmap(NULL, PB_PA_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (base == MAP_FAILED) {
        fprintf(stderr, "property_broker: %s: mmap: %s\n", path, strerror(errno));
        close(fd);
        unlink(path);
        return NULL;
    }
    pb_init_fresh_area(base);
    if (fchmod(fd, 0444) != 0)
        fprintf(stderr, "property_broker: %s: fchmod: %s\n", path, strerror(errno));
    if (getuid() == 0 && fchown(fd, 0, 0) != 0)
        fprintf(stderr, "property_broker: %s: fchown: %s\n", path, strerror(errno));
    close(fd);
    struct pb_area *a = pb_append_area(b, name, path, base, PB_PA_SIZE);
    if (!a) munmap(base, PB_PA_SIZE);
    return a;
}
static int pb_context_sane(const char *context) {
    if (!context || !*context) return 0;
    if (!strcmp(context, ".") || !strcmp(context, "..")) return 0;
    return strchr(context, '/') == NULL;
}
static struct pb_area *pb_get_area(struct pb_broker *b, const char *context, int create) {
    struct pb_area *a = pb_find_area(b, context);
    if (a) return a;
    if (!pb_context_sane(context)) {
        fprintf(stderr, "property_broker: bad context \"%s\"\n", context);
        return NULL;
    }
    char *path = pb_join(b->dir, context);
    if (!path) return NULL;
    struct stat st;
    if (stat(path, &st) == 0) a = pb_open_area(b, context, path);
    else if (create && errno == ENOENT) a = pb_create_area(b, context, path);
    else if (create) fprintf(stderr, "property_broker: %s: %s\n", path, strerror(errno));
    free(path);
    return a;
}
/* ---- contexts files ---- */
static int pb_load_contexts_file(struct pb_broker *b, const char *path) {
    FILE *f = fopen(path, "re");
    if (!f) {
        fprintf(stderr, "property_broker: %s: %s\n", path, strerror(errno));
        return -1;
    }
    char *line = NULL;
    size_t cap = 0;
    ssize_t len;
    int rc = 0;
    while ((len = getline(&line, &cap, f)) >= 0 && rc == 0) {
        char *tokens[8];
        int ntok = 0;
        char *save = NULL;
        char *tok = strtok_r(line, " \t\r\n", &save);
        while (tok && ntok < 8) {
            tokens[ntok++] = tok;
            tok = strtok_r(NULL, " \t\r\n", &save);
        }
        if (!ntok || tokens[0][0] == '#') continue;
        int ctx_idx = -1;
        int is_exact_tok = 0, is_prefix_tok = 0;
        for (int i = 0; i < ntok; i++) {
            if (ctx_idx < 0 && strncmp(tokens[i], "u:", 2) == 0) ctx_idx = i;
            if (!strcmp(tokens[i], "exact")) is_exact_tok = 1;
            if (!strcmp(tokens[i], "prefix")) is_prefix_tok = 1;
        }
        if (ctx_idx < 0) continue;
        const char *pattern = tokens[0];
        const char *context = tokens[ctx_idx];
        struct pb_rule rule;
        memset(&rule, 0, sizeof(rule));
        size_t plen = strlen(pattern);
        if (!strcmp(pattern, "*")) {
            rule.exact = 0;
            rule.prefix = strdup("");
            rule.prefix_len = 0;
        } else if (!is_exact_tok && plen > 2 && !strcmp(pattern + plen - 2, ".*")) {
            rule.exact = 0;
            rule.prefix = strndup(pattern, plen - 1); /* keep the dot */
            rule.prefix_len = plen - 1;
        } else if (!is_exact_tok && plen > 0 && pattern[plen - 1] == '.') {
            rule.exact = 0;
            rule.prefix = strdup(pattern);
            rule.prefix_len = plen;
        } else if (is_prefix_tok && !is_exact_tok) {
            rule.exact = 0;
            rule.prefix = strdup(pattern);
            rule.prefix_len = plen;
        } else {
            rule.exact = 1;
        }
        rule.pattern = strdup(pattern);
        rule.context = strdup(context);
        if (!rule.pattern || !rule.context || (!rule.exact && !rule.prefix)) {
            free(rule.pattern); free(rule.context); free(rule.prefix);
            rc = -1;
            break;
        }
        if (b->nrules == b->rules_cap) {
            size_t next = b->rules_cap ? b->rules_cap * 2 : 32;
            struct pb_rule *grown = realloc(b->rules, next * sizeof(*grown));
            if (!grown) {
                free(rule.pattern); free(rule.context); free(rule.prefix);
                rc = -1;
                break;
            }
            b->rules = grown;
            b->rules_cap = next;
        }
        b->rules[b->nrules++] = rule;
    }
    free(line);
    fclose(f);
    return rc;
}
static char *pb_resolve_context(struct pb_broker *b, const char *name) {
    for (size_t i = 0; i < b->nrules; i++)
        if (b->rules[i].exact && !strcmp(b->rules[i].pattern, name))
            return strdup(b->rules[i].context);
    const char *best = NULL;
    size_t best_len = 0;
    int have_best = 0;
    size_t nlen = strlen(name);
    for (size_t i = 0; i < b->nrules; i++) {
        struct pb_rule *r = &b->rules[i];
        if (r->exact) continue;
        if (r->prefix_len <= nlen && strncmp(name, r->prefix, r->prefix_len) == 0 &&
            (!have_best || r->prefix_len > best_len)) {
            best = r->context;
            best_len = r->prefix_len;
            have_best = 1;
        }
    }
    if (have_best) return strdup(best);
    return strdup(PB_DEFAULT_CONTEXT);
}
/* ---- trie (AOSP prop_area semantics) ---- */
static void *pb_alloc(struct pb_area *a, size_t size, uint32_t *off) {
    size_t aligned = (size + 3) & ~(size_t)3;
    uint32_t used = *pb_bytes_used(a);
    uint32_t limit = (uint32_t)(a->size - PB_HDR_SIZE);
    if ((uint64_t)used + aligned > limit) return NULL;
    *off = used;
    *pb_bytes_used(a) = used + (uint32_t)aligned;
    return pb_data(a) + used;
}
static struct pb_trie_node *pb_new_node(struct pb_area *a, const char *name,
                                        uint32_t namelen, uint32_t *off) {
    size_t size = sizeof(struct pb_trie_node) + namelen + 1;
    void *p = pb_alloc(a, size, off);
    if (!p) return NULL;
    memset(p, 0, size);
    struct pb_trie_node *node = (struct pb_trie_node *)p;
    node->namelen = namelen;
    memcpy(node->name, name, namelen);
    node->name[namelen] = '\0';
    return node;
}
static struct pb_prop_info *pb_new_info(struct pb_area *a, const char *name, uint32_t namelen,
                                        const char *value, uint32_t valuelen, uint32_t *off) {
    size_t size = sizeof(struct pb_prop_info) + namelen + 1;
    uint32_t new_off = 0;
    void *p = pb_alloc(a, size, &new_off);
    if (!p) return NULL;
    memset(p, 0, size);
    struct pb_prop_info *info = (struct pb_prop_info *)p;
    memcpy(info->name, name, namelen);
    info->name[namelen] = '\0';
    if (valuelen >= PB_PROP_VALUE_MAX) {
        uint32_t long_off = 0;
        char *long_loc = (char *)pb_alloc(a, (size_t)valuelen + 1, &long_off);
        if (!long_loc) return NULL;
        memcpy(long_loc, value, valuelen);
        long_loc[valuelen] = '\0';
        uint32_t rel = long_off - new_off;
        uint32_t errlen = (uint32_t)strlen(pb_long_legacy_error);
        pb_store32(&info->serial, (errlen << 24) | PB_LONG_FLAG, memory_order_relaxed);
        memcpy(info->long_property.error_message, pb_long_legacy_error,
               sizeof(pb_long_legacy_error));
        info->long_property.offset = rel;
    } else {
        pb_store32(&info->serial, valuelen << 24, memory_order_relaxed);
        memcpy(info->value, value, valuelen);
        info->value[valuelen] = '\0';
    }
    *off = new_off;
    return info;
}
static int pb_cmp_name(const char *one, uint32_t one_len, const char *two, uint32_t two_len) {
    if (one_len < two_len) return -1;
    if (one_len > two_len) return 1;
    return strncmp(one, two, one_len);
}
static struct pb_trie_node *pb_find_trie_node(struct pb_area *a, struct pb_trie_node *trie,
                                              const char *name, uint32_t namelen, int alloc) {
    struct pb_trie_node *current = trie;
    for (;;) {
        if (!current) return NULL;
        int ret = pb_cmp_name(name, namelen, current->name, current->namelen);
        if (ret == 0) return current;
        if (ret < 0) {
            uint32_t left_off = pb_load32(&current->left);
            if (left_off != 0) {
                current = pb_to_node(a, left_off);
            } else {
                if (!alloc) return NULL;
                uint32_t new_off = 0;
                struct pb_trie_node *nn = pb_new_node(a, name, namelen, &new_off);
                if (nn) pb_store32(&current->left, new_off, memory_order_release);
                return nn;
            }
        } else {
            uint32_t right_off = pb_load32(&current->right);
            if (right_off != 0) {
                current = pb_to_node(a, right_off);
            } else {
                if (!alloc) return NULL;
                uint32_t new_off = 0;
                struct pb_trie_node *nn = pb_new_node(a, name, namelen, &new_off);
                if (nn) pb_store32(&current->right, new_off, memory_order_release);
                return nn;
            }
        }
    }
}
static struct pb_prop_info *pb_find_property(struct pb_area *a, const char *name,
                                             uint32_t namelen, const char *value,
                                             uint32_t valuelen, int alloc) {
    struct pb_trie_node *current = (struct pb_trie_node *)(void *)pb_data(a);
    const char *remaining = name;
    for (;;) {
        const char *sep = strchr(remaining, '.');
        int want_subtree = sep != NULL;
        uint32_t substr_size = want_subtree ? (uint32_t)(sep - remaining)
                                            : (uint32_t)strlen(remaining);
        if (!substr_size) return NULL;
        struct pb_trie_node *root = NULL;
        uint32_t children_off = pb_load32(&current->children);
        if (children_off != 0) {
            root = pb_to_node(a, children_off);
        } else if (alloc) {
            uint32_t new_off = 0;
            root = pb_new_node(a, remaining, substr_size, &new_off);
            if (root) pb_store32(&current->children, new_off, memory_order_release);
        }
        if (!root) return NULL;
        current = pb_find_trie_node(a, root, remaining, substr_size, alloc);
        if (!current) return NULL;
        if (!want_subtree) break;
        remaining = sep + 1;
    }
    uint32_t prop_off = pb_load32(&current->prop);
    if (prop_off != 0) return pb_to_info(a, prop_off);
    if (alloc) {
        uint32_t new_off = 0;
        struct pb_prop_info *info = pb_new_info(a, name, namelen, value, valuelen, &new_off);
        if (info) pb_store32(&current->prop, new_off, memory_order_release);
        return info;
    }
    return NULL;
}
static int pb_info_is_long(struct pb_prop_info *pi) {
    return (pb_load32(&pi->serial) & PB_LONG_FLAG) != 0;
}
static unsigned int pb_info_short_len(struct pb_prop_info *pi) {
    return pb_load32(&pi->serial) >> 24;
}
static const char *pb_info_long_value(struct pb_area *a, struct pb_prop_info *pi) {
    uint64_t off = (uint64_t)((unsigned char *)pi - a->base) + pi->long_property.offset;
    if (off >= a->size) return NULL;
    return (const char *)(a->base + off);
}
static int pb_info_matches(struct pb_area *a, struct pb_prop_info *pi,
                           const char *value, size_t len) {
    if (pb_info_is_long(pi)) {
        const char *lv = pb_info_long_value(a, pi);
        if (!lv) return 0;
        if ((uint64_t)((const unsigned char *)lv - a->base) + len > a->size) return 0;
        return len == strlen(lv) && memcmp(lv, value, len) == 0;
    }
    return pb_info_short_len(pi) == len && memcmp(pi->value, value, len) == 0;
}
static void pb_bump_serial(_Atomic uint32_t *serial) {
    uint32_t cur = atomic_load_explicit(serial, memory_order_relaxed);
    atomic_store_explicit(serial, cur + 1, memory_order_release);
    pb_futex_wake(serial);
}
static void pb_bump_serials(struct pb_broker *b, struct pb_area *area) {
    struct pb_area *serial_area = pb_find_area(b, PB_SERIAL_CONTEXT);
    pb_bump_serial(pb_area_serial(area));
    if (serial_area && serial_area != area) pb_bump_serial(pb_area_serial(serial_area));
}
/* SystemProperties::Update for a short existing prop. Caller enforces the
 * length/ro rules; this is the dirty-backup dance itself. */
static int pb_update(struct pb_broker *b, struct pb_area *a, struct pb_prop_info *pi,
                     const char *value, unsigned int len) {
    if (len >= PB_PROP_VALUE_MAX || pb_info_is_long(pi)) return -1;
    uint32_t serial = pb_load32(&pi->serial);
    unsigned int old_len = serial >> 24;
    if (old_len >= PB_PROP_VALUE_MAX) return -1;
    memcpy(pb_data(a) + sizeof(struct pb_trie_node), pi->value, (size_t)old_len + 1);
    atomic_thread_fence(memory_order_release);
    serial |= 1;
    pb_store32(&pi->serial, serial, memory_order_relaxed);
    memcpy(pi->value, value, len);
    pi->value[len] = '\0';
    atomic_thread_fence(memory_order_release);
    uint32_t new_serial = ((uint32_t)len << 24) | ((serial + 1) & 0xffffffu);
    pb_store32(&pi->serial, new_serial, memory_order_relaxed);
    pb_futex_wake(&pi->serial);
    pb_bump_serials(b, a);
    return 0;
}
static struct pb_prop_info *pb_find_existing(struct pb_broker *b, const char *name,
                                             struct pb_area **area_out) {
    size_t nl = strlen(name);
    for (size_t i = 0; i < b->nareas; i++) {
        struct pb_prop_info *pi = pb_find_property(&b->areas[i], name, (uint32_t)nl, NULL, 0, 0);
        if (pi) {
            *area_out = &b->areas[i];
            return pi;
        }
    }
    return NULL;
}
/* Returns the wire reply (0 ok, 1 fail; a forwarded reply verbatim). */
static uint32_t pb_handle_write(struct pb_broker *b, const char *name, const char *value,
                                uint32_t valuelen, const unsigned char *raw, size_t rawlen) {
    if (pb_is_ctl(name)) {
        if (!b->forward_path || !strcmp(b->forward_path, "-")) {
            if (!b->ctl_logged) {
                fprintf(stderr, "property_broker: %s dropped (no forward socket)\n", name);
                b->ctl_logged = 1;
            }
            return 0;
        }
        if (b->forward_fd < 0) {
            int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
            if (fd < 0) return 1;
            struct sockaddr_un addr;
            memset(&addr, 0, sizeof(addr));
            addr.sun_family = AF_UNIX;
            if (strlen(b->forward_path) >= sizeof(addr.sun_path)) { close(fd); return 1; }
            strcpy(addr.sun_path, b->forward_path);
            if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
                fprintf(stderr, "property_broker: forward connect %s: %s\n",
                        b->forward_path, strerror(errno));
                close(fd);
                return 1;
            }
            b->forward_fd = fd;
        }
        if (pb_write_all(b->forward_fd, raw, rawlen) != 0) {
            close(b->forward_fd);
            b->forward_fd = -1;
            return 1;
        }
        uint32_t reply = 1;
        if (pb_read_full_timed(b->forward_fd, &reply, sizeof(reply), 5000) != 0) {
            close(b->forward_fd);
            b->forward_fd = -1;
            return 1;
        }
        return reply;
    }
    int ro = pb_is_ro(name);
    /* Validate before touching any area: a refused update must leave the
     * existing value intact (init parity; a failed >=92-byte update used
     * to erase the short value it could not replace). */
    if (!ro && valuelen >= PB_PROP_VALUE_MAX) return 1;
    struct pb_area *area = NULL;
    struct pb_prop_info *pi = pb_find_existing(b, name, &area);
    if (pi) {
        if (ro) return 1; /* write-once, init parity */
        return pb_update(b, area, pi, value, valuelen) == 0 ? 0 : 1;
    }
    if (valuelen >= PB_PROP_VALUE_MAX && !ro) return 1;
    char *context = pb_resolve_context(b, name);
    if (!context) return 1;
    area = pb_get_area(b, context, 1);
    free(context);
    if (!area) return 1;
    pi = pb_find_property(area, name, (uint32_t)strlen(name), value, valuelen, 1);
    if (!pi) return 1;
    pb_bump_serials(b, area);
    return 0;
}
static void pb_serve_conn(struct pb_broker *b, int fd) {
    unsigned char raw[8 + PB_MAX_NAME + 4 + PB_MAX_VALUE];
    char name[PB_MAX_NAME + 1];
    char value[PB_MAX_VALUE + 1];
    int handled = 0;
    for (;;) {
        /* Init handles one request per connection and closes it. We allow
         * brief reuse of a connection for further requests, but bound the
         * wait for the next command (5 s for the first, 2 s after a reply):
         * a client that opens a second connection while holding the first
         * open (toybox setprop on a failed ro.* set) would otherwise
         * deadlock against this single-threaded accept loop. */
        struct pollfd pfd = { .fd = fd, .events = POLLIN };
        int pr;
        do { pr = poll(&pfd, 1, handled ? 2000 : 5000); } while (pr < 0 && errno == EINTR);
        if (pr <= 0) return;
        if (pfd.revents & (POLLERR | POLLNVAL)) return;
        if (pb_read_full(fd, raw, 4) != 0) return;
        uint32_t cmd, nl, vl;
        memcpy(&cmd, raw, 4);
        if (cmd == PB_PROP_MSG_SETPROP) {
            /* Legacy fixed-size frame (toybox setprop): 32-byte name and
             * 92-byte value slots, NUL-padded, and NO reply (init parity:
             * the client does not read one). */
            if (pb_read_full(fd, raw + 4, 32 + 92) != 0) return;
            char lname[33], lvalue[93];
            memcpy(lname, raw + 4, 32); lname[32] = '\0';
            memcpy(lvalue, raw + 36, 92); lvalue[92] = '\0';
            size_t ln = strlen(lname);
            size_t lv = strlen(lvalue);
            /* Value must be NUL-terminated within its slot with no
             * embedded NUL before the terminator (the padding itself
             * is NULs, so test only up to the first terminator). */
            if (ln && pb_valid_name(lname, ln) && lv < 92 && !memchr(lvalue, '\0', lv)) {
                /* Verbatim forward for ctl.* needs the SETPROP2 framing
                 * the broker uses internally; synthesize it. */
                unsigned char fwd[8 + PB_MAX_NAME + 4 + PB_MAX_VALUE];
                size_t fl = strlen(lvalue);
                memcpy(fwd, &cmd, 0); /* placeholder overwritten below */
                uint32_t c2 = PB_PROP_MSG_SETPROP2, n2 = (uint32_t)ln, v2 = (uint32_t)fl;
                memcpy(fwd, &c2, 4); memcpy(fwd + 4, &n2, 4);
                memcpy(fwd + 8, lname, ln); memcpy(fwd + 8 + ln, &v2, 4);
                memcpy(fwd + 12 + ln, lvalue, fl);
                (void)pb_handle_write(b, lname, lvalue, (uint32_t)fl, fwd, 12 + ln + fl);
            }
            /* Legacy clients wait for POLLHUP (server closes after the
             * write), capped at 250 ms: close now, as init does, instead
             * of holding the connection in the reuse loop. */
            return;
        }
        if (cmd != PB_PROP_MSG_SETPROP2) {
            /* init parity: reply PROP_ERROR_INVALID_CMD (2) and keep the
             * connection/loop alive instead of dropping the client. */
            uint32_t err = 2;
            if (pb_write_all(fd, &err, 4) != 0) return;
            handled++;
            continue;
        }
        if (pb_read_full(fd, raw + 4, 4) != 0) return;
        memcpy(&nl, raw + 4, 4);
        if (nl == 0 || nl > PB_MAX_NAME) return;
        if (pb_read_full(fd, raw + 8, nl) != 0) return;
        if (pb_read_full(fd, raw + 8 + nl, 4) != 0) return;
        memcpy(&vl, raw + 8 + nl, 4);
        if (vl > PB_MAX_VALUE) return;
        if (pb_read_full(fd, raw + 8 + nl + 4, vl) != 0) return;
        memcpy(name, raw + 8, nl);
        name[nl] = '\0';
        memcpy(value, raw + 8 + nl + 4, vl);
        value[vl] = '\0';
        size_t rawlen = 8 + (size_t)nl + 4 + vl;
        uint32_t reply = 1;
        if (pb_valid_name(name, nl) && !memchr(value, '\0', vl) &&
            !memchr(name, '\0', nl))
            reply = pb_handle_write(b, name, value, vl, raw, rawlen);
        if (pb_write_all(fd, &reply, 4) != 0) return;
        handled++;
    }
}
static int pb_cmp_str(const void *a, const void *c) {
    return strcmp(*(char *const *)a, *(char *const *)c);
}
static int pb_broker_init(struct pb_broker *b, const char *dir,
                          char **context_files, int ncontext_files) {
    memset(b, 0, sizeof(*b));
    b->forward_fd = -1;
    b->dir = strdup(dir);
    if (!b->dir) return -1;
    struct stat st;
    if (stat(dir, &st) != 0) {
        if (errno != ENOENT || mkdir(dir, 0755) != 0 || stat(dir, &st) != 0) {
            fprintf(stderr, "property_broker: area dir %s: %s\n", dir, strerror(errno));
            return -1;
        }
    }
    if (!S_ISDIR(st.st_mode)) {
        fprintf(stderr, "property_broker: %s is not a directory\n", dir);
        return -1;
    }
    for (int i = 0; i < ncontext_files; i++)
        if (pb_load_contexts_file(b, context_files[i]) != 0) return -1;
    DIR *d = opendir(dir);
    if (!d) {
        fprintf(stderr, "property_broker: opendir %s: %s\n", dir, strerror(errno));
        return -1;
    }
    char **names = NULL;
    size_t nnames = 0, cap = 0;
    struct dirent *e;
    while ((e = readdir(d)) != NULL) {
        if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..")) continue;
        if (!strcmp(e->d_name, "property_info")) continue; /* not a prop_area file */
        char *path = pb_join(dir, e->d_name);
        if (!path) continue;
        struct stat fst;
        int regular = stat(path, &fst) == 0 && S_ISREG(fst.st_mode);
        free(path);
        if (!regular) continue;
        if (nnames == cap) {
            size_t next = cap ? cap * 2 : 32;
            char **grown = realloc(names, next * sizeof(*grown));
            if (!grown) break;
            names = grown;
            cap = next;
        }
        names[nnames] = strdup(e->d_name);
        if (names[nnames]) nnames++;
    }
    closedir(d);
    qsort(names, nnames, sizeof(char *), pb_cmp_str);
    for (size_t i = 0; i < nnames; i++) {
        /* Silently skip directory entries that are not prop_area files
         * (seed/context files share the dir in tests): peek at the header
         * and only load files with our magic/version. */
        char *path = pb_join(dir, names[i]);
        int looks = 0;
        if (path) {
            int pfd = open(path, O_RDONLY | O_CLOEXEC);
            if (pfd >= 0) {
                unsigned char hdr[16];
                if (pread(pfd, hdr, sizeof(hdr), 0) == (ssize_t)sizeof(hdr)) {
                    uint32_t mg, vr;
                    memcpy(&mg, hdr + 8, sizeof(mg));
                    memcpy(&vr, hdr + 12, sizeof(vr));
                    looks = mg == PB_AREA_MAGIC && vr == PB_AREA_VERSION;
                }
                close(pfd);
            }
            free(path);
        }
        if (looks) (void)pb_get_area(b, names[i], 0);
        free(names[i]);
    }
    free(names);
    if (!pb_find_area(b, PB_SERIAL_CONTEXT)) {
        if (!pb_get_area(b, PB_SERIAL_CONTEXT, 1))
            fprintf(stderr, "property_broker: cannot create %s in %s (continuing)\n",
                    PB_SERIAL_CONTEXT, dir);
    }
    return 0;
}
static int pb_seed_one(struct pb_broker *b, const char *name, const char *value, size_t vlen) {
    int ro = pb_is_ro(name);
    struct pb_area *area = NULL;
    struct pb_prop_info *pi = pb_find_existing(b, name, &area);
    if (pi) {
        if (pb_info_matches(area, pi, value, vlen)) return 0;
        if (pb_info_is_long(pi)) return -1; /* existing long prop, different value */
        if (vlen >= PB_PROP_VALUE_MAX) return -1; /* update limit for existing props */
        (void)ro; /* seed bypasses the ro write-once rule for updates */
        return pb_update(b, area, pi, value, (unsigned int)vlen);
    }
    if (vlen >= PB_PROP_VALUE_MAX && !ro) return -1;
    char *context = pb_resolve_context(b, name);
    if (!context) return -1;
    area = pb_get_area(b, context, 1);
    free(context);
    if (!area) return -1;
    pi = pb_find_property(area, name, (uint32_t)strlen(name), value, (uint32_t)vlen, 1);
    if (!pi) return -1;
    pb_bump_serials(b, area);
    return 0;
}
static int pb_seed_file(struct pb_broker *b, const char *seedfile) {
    FILE *f = fopen(seedfile, "re");
    if (!f) {
        fprintf(stderr, "property_broker: %s: %s\n", seedfile, strerror(errno));
        return 1;
    }
    char *line = NULL;
    size_t cap = 0;
    ssize_t len;
    int lineno = 0, failures = 0;
    while ((len = getline(&line, &cap, f)) >= 0) {
        lineno++;
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) line[--len] = '\0';
        if (len == 0 || line[0] == '#') continue;
        char *eq = strchr(line, '=');
        if (!eq) {
            fprintf(stderr, "property_broker: %s:%d: no '=' in seed line\n", seedfile, lineno);
            failures++;
            continue;
        }
        *eq = '\0';
        const char *name = line;
        const char *value = eq + 1;
        size_t nlen = strlen(name), vlen = strlen(value);
        if (!pb_valid_name(name, nlen)) {
            fprintf(stderr, "property_broker: %s:%d: bad property name \"%s\"\n",
                    seedfile, lineno, name);
            failures++;
            continue;
        }
        if (pb_seed_one(b, name, value, vlen) != 0) {
            fprintf(stderr, "property_broker: %s:%d: failed to seed %s\n",
                    seedfile, lineno, name);
            failures++;
        }
    }
    free(line);
    fclose(f);
    return failures ? 1 : 0;
}
static int property_broker_main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);
    if (argc >= 2 && !strcmp(argv[1], "--seed")) {
        if (argc < 4) {
            fprintf(stderr, "usage: property_broker --seed <area_dir> <key=value-file> [contexts_file ...]\n");
            return 2;
        }
        struct pb_broker b;
        if (pb_broker_init(&b, argv[2], argv + 4, argc - 4) != 0) return 1;
        return pb_seed_file(&b, argv[3]);
    }
    if (argc < 3 || argc > 4 + 64) {
        fprintf(stderr, "usage: property_broker <socket> <area_dir> [forward_socket|-] [contexts_file ...]\n");
        return 2;
    }
    const char *path = argv[1];
    if (strlen(path) >= sizeof(((struct sockaddr_un *)0)->sun_path)) {
        fprintf(stderr, "property_broker: socket path too long\n");
        return 2;
    }
    struct pb_broker b;
    char **contexts = argc > 4 ? argv + 4 : argv + argc;
    int ncontexts = argc > 4 ? argc - 4 : 0;
    if (pb_broker_init(&b, argv[2], contexts, ncontexts) != 0) return 1;
    b.forward_path = argc > 3 ? argv[3] : NULL;
    int s = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (s < 0) { perror("socket"); return 1; }
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strcpy(addr.sun_path, path);
    unlink(path);
    if (bind(s, (struct sockaddr *)&addr, sizeof(addr)) < 0) { perror("bind"); return 1; }
    chmod(path, 0666);
    if (listen(s, 8) < 0) { perror("listen"); return 1; }
    for (;;) {
        int c = accept(s, NULL, NULL);
        if (c < 0) {
            if (errno == EINTR) continue;
            perror("accept");
            return 1;
        }
        pb_serve_conn(&b, c);
        close(c);
    }
}

#ifndef PROPERTY_BROKER_NO_MAIN
int main(int argc, char **argv) {
    return property_broker_main(argc, argv);
}
#endif
