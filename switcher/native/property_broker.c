/*
 * property_broker: serve a private property domain for the guest.
 *
 *   property_broker <socket> <resetprop>
 *
 * The guest shares One UI's property store and its property service (init),
 * which is why guest_props.sh has to copy, override and restore properties. If
 * the guest namespace maps a private copy of /dev/__properties__ and connects
 * to this service instead (its socket bound over /dev/socket/property_service
 * in the namespace only), its writes stay in the guest's copy: nothing to
 * restore on return.
 *
 * The protocol is Android 12+'s variable-length one, read from the phone's own
 * setprop: u32 cmd (PROP_MSG_SETPROP2 = 0x00020001), u32 name length, name,
 * u32 value length, value; the service answers one u32, 0 for success. A write
 * is applied by the root manager's resetprop (it maps the same private area and
 * sets ro.* too), one process per write: a prototype, a shipped one would map
 * the area itself.
 */
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

#define PROP_MSG_SETPROP2 0x00020001u
#define PROP_NAME_MAX 92
#define PROP_VALUE_MAX 92

static int read_full(int fd, void *buf, size_t n) {
    char *p = buf;
    while (n > 0) {
        ssize_t r = read(fd, p, n);
        if (r <= 0) return -1;
        p += r;
        n -= (size_t)r;
    }
    return 0;
}

/* 0 when resetprop set it. */
static int apply(const char *resetprop, const char *name, const char *value) {
    pid_t pid = fork();
    if (pid < 0) return -1;
    if (pid == 0) {
        execl(resetprop, resetprop, "-n", name, value, (char *)NULL);
        _exit(127);
    }
    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    return WIFEXITED(status) && WEXITSTATUS(status) == 0 ? 0 : -1;
}

static void serve(int fd, const char *resetprop) {
    for (;;) {
        uint32_t cmd, nl, vl;
        if (read_full(fd, &cmd, 4) < 0) return;
        if (cmd != PROP_MSG_SETPROP2) {
            fprintf(stderr, "property_broker: unknown command %u\n", cmd);
            return;
        }
        if (read_full(fd, &nl, 4) < 0 || nl == 0 || nl >= PROP_NAME_MAX) return;
        char name[PROP_NAME_MAX];
        if (read_full(fd, name, nl) < 0) return;
        name[nl] = '\0';
        if (read_full(fd, &vl, 4) < 0 || vl >= PROP_VALUE_MAX) return;
        char value[PROP_VALUE_MAX];
        if (read_full(fd, value, vl) < 0) return;
        value[vl] = '\0';
        int bad = 0;
        for (uint32_t i = 0; i < nl; i++) {
            char c = name[i];
            if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' || c == '.' || c == '-')) bad = 1;
        }
        uint32_t reply = (!bad && apply(resetprop, name, value) == 0) ? 0 : 1;
        if (write(fd, &reply, 4) != 4) return;
    }
}

int main(int argc, char **argv) {
    if (argc != 3) {
        fprintf(stderr, "usage: property_broker <socket> <resetprop>\n");
        return 2;
    }
    const char *path = argv[1];
    if (strlen(path) >= sizeof(((struct sockaddr_un *)0)->sun_path)) {
        fprintf(stderr, "property_broker: socket path too long\n");
        return 2;
    }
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
        serve(c, argv[2]);
        close(c);
    }
}
