/* OneOS experimental guest root. No host root-manager APIs or host permission DB.
 * GPL-3.0-or-later. Linux/Android, built static for each supported ABI.
 * This is a session runtime, not a security boundary against hostile root code.
 *
 * Modes (argv[1]): the su daemon/client modes (--daemon is internal; plain
 * invocation is the client), --unpack, --host-audit, --guard-exec,
 * --launch, --oneos-info/list/grant/revoke, plus:
 *
 *   --binderfs-add <binderfs_dir> <name>
 *        Folded-in binderfs_add: BINDER_CTL_ADD on <binderfs_dir>/binder-control,
 *        prints "<name> <major>:<minor>".
 *
 *   --plan <file>    Execute a TSV plan in-process (no fork per op).
 *        Tab-separated fields, '#' comment lines and empty lines skipped.
 *        Paths containing a tab or newline are NOT supported (unavoidable in
 *        a tab-delimited line format), and op fields never contain either.
 *          mount   <fstype|-> <src> <dst> <flags|-> <data|->
 *                  flags are comma-names: bind,rbind,ro,rw,nosuid,nodev,
 *                  noexec,remount,private,slave,rslave,shared,unbindable
 *          umount  <dst> <detach|force|->
 *          mkdir   <path> <mode-octal>
 *          chmod   <path> <mode-octal> <follow 0|1>
 *          chown   <path> <uid> <gid> <follow 0|1>
 *          chcon   <path> <selinux-context> <follow 0|1>
 *          symlink <target> <path>
 *          copy    <src> <dst>
 *          barrier
 *        Ops accumulate into a batch; a barrier line (and the tail of a plan
 *        that contained a barrier) runs the batch in parallel with up to 8
 *        worker threads, other batches run sequentially in order. Failed ops
 *        in a parallel batch are retried once sequentially before being
 *        reported, so scheduling races between independent ops do not turn
 *        into spurious failures. Each failure prints
 *        "FAIL <lineno> <op> <path> <strerror>" to stderr and execution
 *        continues; exit is 1 if any op failed, else 0.
 *
 *   --copy-patch <src> <dst> <specfile>
 *        Copy src to dst (FICLONE reflink, then copy_file_range, then
 *        read/write), then apply spec lines
 *        "<offset-hex> <expected-hex|-> <new-hex>": the expected bytes at
 *        offset are verified with pread ('-' skips verification), then the
 *        new bytes are pwritten. On a verification mismatch dst is unlinked
 *        and the exit code is 2; other errors also unlink dst and exit 1.
 *        If src and dst are the same file (same path, or hardlink/symlink
 *        to the same inode) the copy is skipped and dst is patched in place;
 *        in that case dst is preserved (not unlinked) on failure. On success
 *        a single SHA-256 hex digest of dst is printed.
 *
 *   --bpf-batch <specfile>
 *        Each non-empty, non-comment line is one oneos_bpf_ringbuf subcommand
 *        argument list (create/alias/sockops-create/sockops-remove/
 *        array-create/remove plus their args); all run in this one process
 *        via the refactored oneos_bpf_ringbuf dispatch, with the memlock
 *        limit raised once and each SELinux label directory read once.
 *        Continues on error; exit is nonzero if any line failed.
 *
 *   --sha256 <file>  Print the SHA-256 hex digest of a file.
 *
 *   --prop-broker <socket> <area_dir> [forward_socket|-] [contexts ...]
 *   --prop-seed <area_dir> <key=value-file> [contexts ...]
 *        The property_broker v2 modes (see property_broker.c), included
 *        below with its main suppressed and forwarded to its entry point.
 *
 *   --recv-batch <partdir> <manifest>
 *        Read the receive-many stream from stdin (one root session for a
 *        whole setup): per file a fixed 160-byte header
 *        (<bytes:16><sha256:64><name:80>, space-padded) then the payload.
 *        Every read requests exactly the bytes it needs — shell dd/head
 *        over-read a pipe into their buffers and discard the excess,
 *        which misaligns the next header. Payloads land in
 *        <partdir>/<name>.part, SHA-256 verified; per file one stdout
 *        line "OK <sha> <name>", or "BAD <name|-> <reason>" (hdr, name,
 *        space, short, sha, write) with exit 2. Names must be listed in
 *        the manifest (one per line); exit 0 on clean EOF, 1 on setup/IO
 *        errors. The caller owns placement (attic, mode, rename).
 *
 *   --sample-read    Read NUL-delimited file paths from stdin until EOF
 *        (find ... -print0 | guest_root --sample-read, as used by
 *        check_host_apex.sh to probe APEX files without reading them whole).
 *        Each regular file (symlinks followed) is sampled with up to three
 *        64 KiB pread windows, or read whole if under 192 KiB; paths whose
 *        sample fails are printed to stdout, one per line. Exit 0 if all
 *        sampled reads are ok, 1 if any failed, 2 on usage/setup errors.
 */
#define _GNU_SOURCE
#include <sys/socket.h>
#include <sys/statvfs.h>
#include <sys/un.h>
#include <sys/stat.h>
#include <sys/mount.h>
#include <sys/xattr.h>
#include <sys/wait.h>
#include <pthread.h>
#include <sys/ptrace.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <sys/ioctl.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <linux/audit.h>
#include <stddef.h>
#include <fcntl.h>
#include <poll.h>
#include <time.h>
#include <signal.h>
#include <errno.h>
#include <unistd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

#define BASE "/data/adb/oneos"
#define SOCK BASE "/run/su.sock"
#define GRANTS BASE "/grants"
#define PACKAGES "/data/system/packages.list"
#define MANAGER "com.fahadali.oneos.guest"
#define MAX_CMD 65536
struct request { uint32_t magic, op, length; };
enum { RUN=1, LIST=2, GRANT=3, REVOKE=4, INFO=5 };
static int write_all(int fd, const void *buf, size_t n) {
    const char *p=buf;
    while(n) { ssize_t k=write(fd,p,n); if(k<0&&errno==EINTR)continue; if(k<=0)return -1; p+=k;n-=(size_t)k; }
    return 0;
}
/* Bounded nonblocking write for caller-supplied descriptors (A5): an unprivileged client
 * can pass a full pipe and never read it, which would otherwise block the single-threaded
 * daemon forever on dprintf/write. Temporarily enable O_NONBLOCK and cap total wait. */
static int write_client_bounded(int fd, const void *buf, size_t n, int timeout_ms) {
    if(fd<0)return -1;
    int flags=fcntl(fd,F_GETFL);
    if(flags<0)return -1;
    int restore=(flags&O_NONBLOCK)==0;
    if(restore&&fcntl(fd,F_SETFL,flags|O_NONBLOCK)<0)return -1;
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC,&ts);
    int64_t deadline=(int64_t)ts.tv_sec*1000+ts.tv_nsec/1000000+timeout_ms;
    const char *p=buf;
    int rc=0;
    while(n) {
        ssize_t k=write(fd,p,n);
        if(k>0){p+=k;n-=(size_t)k;continue;}
        if(k<0&&errno==EINTR)continue;
        if(k<0&&(errno==EAGAIN||errno==EWOULDBLOCK)){
            clock_gettime(CLOCK_MONOTONIC,&ts);
            int64_t now=(int64_t)ts.tv_sec*1000+ts.tv_nsec/1000000;
            if(now>=deadline){rc=-1;break;}
            struct pollfd pfd={.fd=fd,.events=POLLOUT};
            int pr=poll(&pfd,1,(int)(deadline-now));
            if(pr<0&&errno==EINTR)continue;
            if(pr<=0||(pfd.revents&(POLLERR|POLLHUP|POLLNVAL))){rc=-1;break;}
            continue;
        }
        rc=-1;break;
    }
    if(restore)(void)fcntl(fd,F_SETFL,flags);
    return rc;
}
static void reap(int sig) { (void)sig;while(waitpid(-1,NULL,WNOHANG)>0){} }
static int safe_package(const char *s) {
    if (!*s || strlen(s)>255)return 0;
    for(;*s;s++)if(!((*s>='a'&&*s<='z')||(*s>='A'&&*s<='Z')||(*s>='0'&&*s<='9')||*s=='_'||*s=='.'))return 0;
    return 1;
}
static int parse_pkg_uid(const char *line, char p[256], unsigned *uid) {
    while (*line == ' ' || *line == '\t') line++;
    size_t i = 0;
    while (line[i] && line[i] != ' ' && line[i] != '\t' && line[i] != '\n' && line[i] != '\r') {
        if (i >= 255) return 0;
        p[i] = line[i];
        i++;
    }
    if (!i || (line[i] != ' ' && line[i] != '\t')) return 0;
    p[i] = 0;
    char *end = NULL;
    errno = 0;
    unsigned long v = strtoul(line + i + 1, &end, 10);
    if (errno || end == line + i + 1 || v > 0xffffffffUL) return 0;
    if (*end && *end != ' ' && *end != '\t' && *end != '\n' && *end != '\r') return 0;
    *uid = (unsigned)v;
    return 1;
}
struct grant_row { char p[256]; unsigned u; };
static size_t load_grants(struct grant_row **out) {
    *out = NULL;
    FILE *f = fopen(GRANTS, "re");
    if (!f) return 0;
    size_t n = 0, cap = 16;
    struct grant_row *rows = malloc(cap * sizeof(*rows));
    if (!rows) { fclose(f); return 0; }
    char line[512], p[256];
    unsigned u;
    while (fgets(line, sizeof(line), f)) {
        if (!parse_pkg_uid(line, p, &u)) continue;
        if (n == cap) {
            size_t next = cap * 2;
            struct grant_row *grown = realloc(rows, next * sizeof(*rows));
            if (!grown) break;
            rows = grown;
            cap = next;
        }
        memcpy(rows[n].p, p, strlen(p) + 1);
        rows[n].u = u;
        n++;
    }
    fclose(f);
    *out = rows;
    return n;
}
static int in_grants(const struct grant_row *rows, size_t n, const char *package, unsigned uid) {
    for (size_t i = 0; i < n; i++) if (rows[i].u == uid && !strcmp(rows[i].p, package)) return 1;
    return 0;
}
struct package_row { char p[256]; unsigned u; };
static size_t load_packages(struct package_row **out) {
    *out = NULL;
    FILE *f = fopen(PACKAGES, "re");
    if (!f) return 0;
    size_t n = 0, cap = 64;
    struct package_row *rows = malloc(cap * sizeof(*rows));
    if (!rows) { fclose(f); return 0; }
    char line[8192], p[256];
    unsigned u;
    while (fgets(line, sizeof(line), f)) {
        if (!parse_pkg_uid(line, p, &u)) continue;
        if (n == cap) {
            size_t next = cap * 2;
            struct package_row *grown = realloc(rows, next * sizeof(*rows));
            if (!grown) break;
            rows = grown;
            cap = next;
        }
        memcpy(rows[n].p, p, strlen(p) + 1);
        rows[n].u = u;
        n++;
    }
    fclose(f);
    *out = rows;
    return n;
}
/* Stat-keyed caches for GRANTS and PACKAGES. The daemon's serve() loop is
 * single-threaded for management ops (RUN jobs fork and never touch these),
 * and the --plan/--bpf-batch worker threads never call the getters, so no
 * locking is needed. A getter re-stats the file on every call and only
 * re-reads it when (dev, ino, size, mtime) changed; edit_grant() invalidates
 * the grants cache after its atomic rename so the new file is picked up.
 * Returned rows are owned by the cache and must not be freed by callers. */
struct file_key { dev_t dev; ino_t ino; off_t size; time_t mtime; long mtime_nsec; };
static int file_key_of(const char *path, struct file_key *k) {
    struct stat st;
    if (stat(path, &st) != 0) return 0;
    k->dev = st.st_dev;
    k->ino = st.st_ino;
    k->size = st.st_size;
    k->mtime = st.st_mtim.tv_sec;
    k->mtime_nsec = st.st_mtim.tv_nsec;
    return 1;
}
static int file_key_eq(const struct file_key *a, const struct file_key *b) {
    return a->dev == b->dev && a->ino == b->ino && a->size == b->size &&
           a->mtime == b->mtime && a->mtime_nsec == b->mtime_nsec;
}
static struct grant_row *grants_cache;
static size_t grants_cache_n;
static struct file_key grants_cache_key;
static int grants_cache_valid;
static struct package_row *packages_cache;
static size_t packages_cache_n;
static struct file_key packages_cache_key;
static int packages_cache_valid;
static struct grant_row *get_grants_cached(size_t *out_n) {
    *out_n = 0;
    struct file_key k;
    if (!file_key_of(GRANTS, &k)) {
        free(grants_cache); grants_cache = NULL; grants_cache_n = 0; grants_cache_valid = 0;
        return NULL;
    }
    if (grants_cache_valid && file_key_eq(&k, &grants_cache_key)) {
        *out_n = grants_cache_n;
        return grants_cache;
    }
    struct grant_row *rows = NULL;
    size_t n = load_grants(&rows);
    free(grants_cache);
    grants_cache = rows;
    grants_cache_n = n;
    struct file_key k2;
    if (file_key_of(GRANTS, &k2)) { grants_cache_key = k2; grants_cache_valid = 1; }
    else grants_cache_valid = 0;
    *out_n = n;
    return grants_cache;
}
static struct package_row *get_packages_cached(size_t *out_n) {
    *out_n = 0;
    struct file_key k;
    if (!file_key_of(PACKAGES, &k)) {
        free(packages_cache); packages_cache = NULL; packages_cache_n = 0; packages_cache_valid = 0;
        return NULL;
    }
    if (packages_cache_valid && file_key_eq(&k, &packages_cache_key)) {
        *out_n = packages_cache_n;
        return packages_cache;
    }
    struct package_row *rows = NULL;
    size_t n = load_packages(&rows);
    free(packages_cache);
    packages_cache = rows;
    packages_cache_n = n;
    struct file_key k2;
    if (file_key_of(PACKAGES, &k2)) { packages_cache_key = k2; packages_cache_valid = 1; }
    else packages_cache_valid = 0;
    *out_n = n;
    return packages_cache;
}
static void invalidate_grants_cache(void) { grants_cache_valid = 0; }
static int package_uid(const char *package, unsigned *uid) {
    size_t n = 0;
    struct package_row *rows = get_packages_cached(&n);
    if (!rows) return 0;
    for (size_t i = 0; i < n; i++)
        if (!strcmp(rows[i].p, package)) { *uid = rows[i].u; return 1; }
    return 0;
}
static int allowed(unsigned uid) {
    if(uid==0)return 1; /* already-root guest boot helpers */
    size_t ng = 0;
    struct grant_row *grants = get_grants_cached(&ng);
    if (!grants || !ng) return 0;
    int has_uid = 0;
    for (size_t i = 0; i < ng; i++) if (grants[i].u == uid) { has_uid = 1; break; }
    if (!has_uid) return 0;
    size_t np = 0;
    struct package_row *rows = get_packages_cached(&np);
    if (!rows) return 0;
    for (size_t i = 0; i < np; i++)
        if (rows[i].u == uid && in_grants(grants, ng, rows[i].p, rows[i].u)) return 1;
    return 0;
}
static int same_root(pid_t pid) {
    char p[64];struct stat peer,own;
    snprintf(p,sizeof(p),"/proc/%d/root",pid);
    return !stat(p,&peer)&&!stat("/",&own)&&peer.st_dev==own.st_dev&&peer.st_ino==own.st_ino;
}
/* Read-only KernelSU live state. The two magic words request a driver fd;
 * they are not Linux's reboot magic. No root profiles/features are changed.
 * ABI follows KernelSU uapi/supercall.h (GPL-2.0), ioctl-first API. */
static int host_audit(void) {
    if(getuid()!=0)return 1;
    int fd=-1;syscall(SYS_reboot,0xDEADBEEFUL,0xCAFEBABEUL,0,&fd);
    if(fd<0){fprintf(stderr,"OneOS: live root-provider audit unsupported\n");return 1;}
    unsigned manager=0;
    if(ioctl(fd,0x80004B0AUL,&manager)){close(fd);return 1;}
    printf("manager %u\n",manager);
    struct {uint16_t count,total;uint32_t uid[65535];} *list=calloc(1,sizeof(*list));
    if(!list){close(fd);return 1;}
    for(unsigned allow=0;allow<2;allow++){
        list->count=65535;
        unsigned long command=_IOC(_IOC_READ|_IOC_WRITE,'K',allow?6:7,4);
        if(ioctl(fd,command,list)){
            struct {uint32_t uid[128],count;uint8_t allow;} legacy={0};
            legacy.allow=(uint8_t)allow;
            if(ioctl(fd,allow?0xC0004B06UL:0xC0004B07UL,&legacy)||legacy.count>=128){free(list);close(fd);return 1;}
            list->count=(uint16_t)legacy.count;list->total=list->count;memcpy(list->uid,legacy.uid,list->count*sizeof(uint32_t));
        }
        if(list->count!=list->total){free(list);close(fd);return 1;}
        for(unsigned i=0;i<list->count;i++){
            struct {uint32_t uid;uint8_t value;} unmount={list->uid[i],0};
            if(ioctl(fd,0xC0004B09UL,&unmount)){free(list);close(fd);return 1;}
            printf("%s %u unmount=%u\n",allow?"allow":"deny",list->uid[i],unmount.value);
        }
    }
    free(list);close(fd);return 0;
}
static int edit_grant(const char *package,int add) {
    unsigned uid;if(!safe_package(package)||!package_uid(package,&uid))return -1;
    /* Existing rows come from the stat-keyed cache (package_uid above used
     * the packages cache); the cache is invalidated after the rename below
     * so the next allowed()/get_grants_cached() re-reads the new file. The
     * cached pointer stays valid while we write: nothing else mutates the
     * cache on this single-threaded management path. */
    size_t ng=0;
    struct grant_row *grants=get_grants_cached(&ng);
    int fd=open(GRANTS ".new",O_CREAT|O_EXCL|O_WRONLY|O_CLOEXEC|O_NOFOLLOW,0600);if(fd<0)return -1;
    FILE *out=fdopen(fd,"w");
    if(!out){close(fd);unlink(GRANTS ".new");return -1;}
    if(grants)for(size_t i=0;i<ng;i++)if(strcmp(grants[i].p,package))fprintf(out,"%s %u\n",grants[i].p,grants[i].u);
    if(add)fprintf(out,"%s %u\n",package,uid);
    int ok=!ferror(out)&&fflush(out)==0&&fsync(fd)==0; if(fclose(out))ok=0;
    if(!ok||rename(GRANTS ".new",GRANTS)){unlink(GRANTS ".new");invalidate_grants_cache();return -1;}
    invalidate_grants_cache();
    return 0;
}
static int list_apps(int out) {
    FILE *f=fopen(PACKAGES,"re");if(!f)return -1;
    #ifdef GRANTS
    size_t ng=0;struct grant_row *grants=get_grants_cached(&ng);
    #endif
    char line[8192],p[256],buf[16384];unsigned u;size_t off=0;
    int err=0;
    while(fgets(line,sizeof(line),f)){
        #ifdef GRANTS
        if(!parse_pkg_uid(line,p,&u)||!safe_package(p)||!strcmp(p,MANAGER))continue;
        int ok=in_grants(grants,ng,p,u);
        #else
        if(sscanf(line,"%255s %u",p,&u)!=2||!safe_package(p)||!strcmp(p,MANAGER))continue;
        int ok=granted(p,u);
        #endif
        int n=snprintf(buf+off,sizeof(buf)-off,"%s %u %d\n",p,u,ok);
        if(n<0){err=-1;break;}
        if((size_t)n>=sizeof(buf)-off){
            if(write_client_bounded(out,buf,off,500)<0){err=-1;off=0;break;}
            off=0;
            n=snprintf(buf,sizeof(buf),"%s %u %d\n",p,u,ok);
            if(n<=0||(size_t)n>=sizeof(buf)){err=-1;break;}
        }
        off+=(size_t)n;
    }
    if(ferror(f))err=-1;
    if(!err&&off&&write_client_bounded(out,buf,off,500)<0)err=-1;
    /* Cached grants are owned by the cache: do not free here. */
    fclose(f);
    return err;
}
/* Take exactly three stdio descriptors; close every delivered surplus fd,
 * including padding-sized fourth descriptors and subsequent SCM_RIGHTS headers.
 * The caller closes the retained descriptors even when this returns false. */
static int take_stdio_fds(struct msghdr *msg, int fds[3]) {
    size_t count=0;
    int malformed=0;
    for(struct cmsghdr *cm=CMSG_FIRSTHDR(msg);cm;cm=CMSG_NXTHDR(msg,cm)) {
        size_t remaining=(size_t)((char*)msg->msg_control+msg->msg_controllen-(char*)cm);
        if(cm->cmsg_len<CMSG_LEN(0)){malformed=1;break;}
        size_t length=cm->cmsg_len;
        if(length>remaining){length=remaining;malformed=1;}
        if(cm->cmsg_level!=SOL_SOCKET||cm->cmsg_type!=SCM_RIGHTS)continue;
        size_t bytes=length-CMSG_LEN(0);
        if(bytes%sizeof(int))malformed=1;
        for(size_t i=0;i<bytes/sizeof(int);i++) {
            int fd;memcpy(&fd,(char*)CMSG_DATA(cm)+i*sizeof(int),sizeof(fd));
            if(count<3)fds[count]=fd;else close(fd);
            count++;
        }
    }
    return count==3&&!malformed&&!(msg->msg_flags&(MSG_TRUNC|MSG_CTRUNC));
}
static void serve(int server) {
    /* Serialize management, fork only command jobs. Bound malformed clients. */
    for(;;){
        int c=accept4(server,NULL,NULL,SOCK_CLOEXEC);if(c<0){if(errno==EINTR)continue;exit(1);}
        struct timeval timeout={5,0};
        setsockopt(c,SOL_SOCKET,SO_RCVTIMEO,&timeout,sizeof(timeout));
        setsockopt(c,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof(timeout));
        struct ucred cred;socklen_t cl=sizeof(cred);
        char payload[sizeof(struct request)+MAX_CMD],control[CMSG_SPACE(3*sizeof(int))]={0};
        struct iovec iov={payload,sizeof(payload)};struct msghdr msg={0};
        msg.msg_iov=&iov;msg.msg_iovlen=1;msg.msg_control=control;msg.msg_controllen=sizeof(control);
        ssize_t n=recvmsg(c,&msg,MSG_CMSG_CLOEXEC);int fds[3]={-1,-1,-1};int status=126;
        int stdio_valid=n>=0&&take_stdio_fds(&msg,fds);
        struct request r={0};if(n>=(ssize_t)sizeof(r))memcpy(&r,payload,sizeof(r));
        int valid=n>=(ssize_t)sizeof(r)&&r.magic==0x4f535255&&r.length<MAX_CMD&&n==(ssize_t)(sizeof(r)+r.length)&&
            stdio_valid&&fds[0]>=0&&fds[1]>=0&&fds[2]>=0&&
            !getsockopt(c,SOL_SOCKET,SO_PEERCRED,&cred,&cl)&&same_root(cred.pid);
        if(valid){
            char *arg=payload+sizeof(r);arg[r.length]=0;unsigned manager=0;
            int admin=cred.uid==0||(package_uid(MANAGER,&manager)&&cred.uid==manager);
            if(r.op==INFO&&admin){
                char info[128];
                int ilen=snprintf(info,sizeof(info),"OneOS guest root API 1 manager=%s\n",MANAGER);
                status=(ilen>0&&(size_t)ilen<sizeof(info)&&write_client_bounded(fds[1],info,(size_t)ilen,250)==0)?0:1;
            }
            else if(r.op==LIST&&admin){status=list_apps(fds[1])?1:0;}
            else if((r.op==GRANT||r.op==REVOKE)&&admin)status=edit_grant(arg,r.op==GRANT)?1:0;
            else if(r.op==RUN&&(admin||allowed(cred.uid))){
                pid_t handler=fork();
                if(handler>0){for(int j=0;j<3;j++)close(fds[j]);close(c);continue;}
                if(handler<0){for(int j=0;j<3;j++)close(fds[j]);close(c);continue;}
                signal(SIGCHLD,SIG_DFL);
                pid_t job=fork();
                if(job==0){
                    close(server);close(c);setsid();
                    for(int j=0;j<3;j++)dup2(fds[j],j);
                    for(int j=0;j<3;j++)if(fds[j]>2)close(fds[j]);
                    clearenv();setenv("PATH","/system/bin:/system/xbin:/data/adb/ksu/bin",1);
                    setenv("HOME","/",1);setenv("USER","root",1);setenv("LOGNAME","root",1);
                    setenv("ANDROID_ROOT","/system",1);setenv("ANDROID_DATA","/data",1);
                    setenv("ANDROID_ART_ROOT","/apex/com.android.art",1);
                    setenv("ANDROID_I18N_ROOT","/apex/com.android.i18n",1);
                    setenv("ANDROID_TZDATA_ROOT","/apex/com.android.tzdata",1);
                    if(chdir("/")<0)_exit(126);
                    if(!access("/data/oneos_genv.sh",R_OK)){
                        if(r.length)execl("/system/bin/sh","sh","/data/oneos_genv.sh","/system/bin/sh","-c",arg,NULL);
                        else execl("/system/bin/sh","sh","/data/oneos_genv.sh","/system/bin/sh",NULL);
                    }
                    if(r.length)execl("/system/bin/sh","sh","-c",arg,NULL);
                    else execl("/system/bin/sh","sh",NULL);
                    _exit(127);
                }
                close(server);
                if(job>0){int w=0;pid_t got;do{got=waitpid(job,&w,0);}while(got<0&&errno==EINTR);
                    status=got==job?(WIFEXITED(w)?WEXITSTATUS(w):128+WTERMSIG(w)):1;}
                (void)write_client_bounded(c,&status,sizeof(status),500);_exit(0);
            }else{
                static const char denied[]="OneOS: root permission denied; open Guest root in the OneOS guest app.\n";
                (void)write_client_bounded(fds[2],denied,sizeof(denied)-1,250);
            }
        }
        (void)write_client_bounded(c,&status,sizeof(status),500);
        for(int j=0;j<3;j++)if(fds[j]>=0)close(fds[j]);
        close(c);
    }
}
/* Extract only plain files from OneOS's normalized stream. No ZIP installers run
 * as host root. openat(O_NOFOLLOW) checks every directory component. */
static int unpack(const char *dest) {
    int root=open(dest,O_RDONLY|O_DIRECTORY|O_CLOEXEC|O_NOFOLLOW);if(root<0)return 1;
    char header[128],path[1024],buf[16384];unsigned count=0;uint64_t total=0;
    if(!fgets(header,sizeof(header),stdin)||strcmp(header,"ONEOS1\n")){close(root);return 1;}
    for(;;){
        unsigned len,mode;unsigned long long size;
        char extra;
        if(!fgets(header,sizeof(header),stdin)||!strchr(header,'\n')||sscanf(header,"%u %llu %o %c",&len,&size,&mode,&extra)!=3)break;
        if(!len){int extra=fgetc(stdin);close(root);return size==0&&mode==0&&extra==EOF?0:1;}
        if(len>=sizeof(path)||++count>50000||size>536870912ULL||(total+=size)>1073741824ULL)break;
        if(fread(path,1,len,stdin)!=len)break;
        path[len]=0;
        if(path[0]=='/'||memchr(path,0,len)||path[len-1]=='/')break;
        int dir=dup(root),bad=0;char *part=path,*next;
        while((next=strchr(part,'/'))){*next=0;
            if(!*part||!strcmp(part,".")||!strcmp(part,"..")){bad=1;break;}
            if(mkdirat(dir,part,0755)&&errno!=EEXIST){bad=1;break;}
            int child=openat(dir,part,O_RDONLY|O_DIRECTORY|O_CLOEXEC|O_NOFOLLOW);close(dir);dir=child;
            if(dir<0){bad=1;break;}part=next+1;
        }
        if(bad||!strcmp(part,".")||!strcmp(part,"..")){if(dir>=0)close(dir);break;}
        int out=openat(dir,part,O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC,(mode&0111)?0755:0644);close(dir);if(out<0)break;
        uint64_t left=size;while(left){size_t take=left>sizeof(buf)?sizeof(buf):(size_t)left;
            if(fread(buf,1,take,stdin)!=take||write_all(out,buf,take)){bad=1;break;}left-=take;}
        close(out);if(bad)break;
    }
    close(root);return 1;
}
static int client(int op,const char *arg) {
    int c=socket(AF_UNIX,SOCK_SEQPACKET|SOCK_CLOEXEC,0);if(c<0)return 1;
    struct sockaddr_un addr={.sun_family=AF_UNIX};strcpy(addr.sun_path,SOCK);
    if(connect(c,(struct sockaddr*)&addr,sizeof(addr))){perror("OneOS guest root");close(c);return 1;}
    size_t len=strlen(arg);if(len>=MAX_CMD){close(c);return 1;}
    struct request r={0x4f535255,(uint32_t)op,(uint32_t)len};struct iovec io[2]={{&r,sizeof(r)},{(void*)arg,len}};
    char control[CMSG_SPACE(3*sizeof(int))]={0};struct msghdr msg={0};
    msg.msg_iov=io;msg.msg_iovlen=2;msg.msg_control=control;msg.msg_controllen=sizeof(control);
    struct cmsghdr *cm=CMSG_FIRSTHDR(&msg);cm->cmsg_level=SOL_SOCKET;cm->cmsg_type=SCM_RIGHTS;cm->cmsg_len=CMSG_LEN(3*sizeof(int));
    int fds[3]={0,1,2};memcpy(CMSG_DATA(cm),fds,sizeof(fds));
    if(sendmsg(c,&msg,MSG_NOSIGNAL)<0){perror("sendmsg");close(c);return 1;}
    int status=1;if(recv(c,&status,sizeof(status),MSG_WAITALL)!=(ssize_t)sizeof(status))status=1;close(c);return status;
}
/* Prevent Vector's dex2oat helper from entering host init's mount namespace.
 * This filter is inherited across fork/exec; failure is fatal. */
static int guard_exec(char **argv) {
    struct sock_filter code[]={
        BPF_STMT(BPF_LD|BPF_W|BPF_ABS,offsetof(struct seccomp_data,arch)),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K,AUDIT_ARCH_AARCH64,1,0),
        BPF_STMT(BPF_RET|BPF_K,SECCOMP_RET_KILL_PROCESS),
        BPF_STMT(BPF_LD|BPF_W|BPF_ABS,offsetof(struct seccomp_data,nr)),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K,__NR_setns,0,1),
        BPF_STMT(BPF_RET|BPF_K,SECCOMP_RET_ERRNO|EPERM),
        BPF_STMT(BPF_RET|BPF_K,SECCOMP_RET_ALLOW)};
    struct sock_fprog filter={sizeof(code)/sizeof(code[0]),code};
    if(prctl(PR_SET_NO_NEW_PRIVS,1,0,0,0)||prctl(PR_SET_SECCOMP,SECCOMP_MODE_FILTER,&filter)){perror("guest namespace guard");return 1;}
    execv(argv[0],argv);perror("exec");return 1;
}
/* Catch only our child's app_process exec, never seize host init or scan PIDs. */
static int launch(void) {
    pid_t pid=fork();if(pid<0)return 1;
    if(!pid){if(ptrace(PTRACE_TRACEME,0,0,0))_exit(126);execl("/data/zygote_exec","zygote_exec",NULL);_exit(127);}
    int w;char path[64],exe[512];snprintf(path,sizeof(path),"/proc/%d/exe",pid);
    for(int i=0;i<8;i++){
        if(waitpid(pid,&w,0)!=pid||!WIFSTOPPED(w))return 1;
        ssize_t n=readlink(path,exe,sizeof(exe)-1);if(n<0)return 1;exe[n]=0;
        if(strstr(exe,"/app_process64")){
            /* At an exec-event stop, DETACH's signal argument need not be
             * delivered. Queue a real SIGSTOP, detach without injecting a
             * signal, and confirm a group-stop before the tracer handoff. */
            if(kill(pid,SIGSTOP)||ptrace(PTRACE_DETACH,pid,0,0))return 1;
            pid_t stopped;
            do { stopped=waitpid(pid,&w,WUNTRACED); } while(stopped<0&&errno==EINTR);
            if(stopped!=pid||!WIFSTOPPED(w)||WSTOPSIG(w)!=SIGSTOP){kill(pid,SIGKILL);waitpid(pid,NULL,0);return 1;}
            char number[24];snprintf(number,sizeof(number),"%d",pid);
            pid_t injector=fork();if(!injector){execl(BASE "/bin/zygisk-ptrace64","zygisk-ptrace64","trace",number,"--spawn",NULL);_exit(127);}
            if(injector<0)return 1;
            int result;while(waitpid(injector,&result,0)<0&&errno==EINTR){}
            if(!WIFEXITED(result)||WEXITSTATUS(result)){kill(pid,SIGKILL);waitpid(pid,NULL,0);fprintf(stderr,"OneOS: guest injection failed; boot aborted\n");return 1;}
            FILE *proof=fopen(BASE "/run/injection.pid","we");
            if(proof){fprintf(proof,"%d\n",pid);fclose(proof);}
            kill(pid,SIGCONT);while(waitpid(pid,&w,0)<0&&errno==EINTR){}
            unlink(BASE "/run/injection.pid");return WIFEXITED(w)?WEXITSTATUS(w):1;
        }
        if(ptrace(PTRACE_SETOPTIONS,pid,0,(void*)(long)PTRACE_O_TRACEEXEC)||ptrace(PTRACE_CONT,pid,0,0))return 1;
    }
    kill(pid,SIGKILL);waitpid(pid,NULL,0);return 1;
}
/* ---- SHA-256 (FIPS 180-4), small self-contained implementation ---- */
struct sha256_ctx {
    uint32_t state[8];
    uint64_t bitlen;
    unsigned char data[64];
    uint32_t datalen;
};
#define SHA256_ROTR(x,n) (((x) >> (n)) | ((x) << (32 - (n))))
static void sha256_transform(struct sha256_ctx *ctx, const unsigned char data[]) {
    static const uint32_t k[64] = {
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
        0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
        0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
        0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
        0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
    };
    uint32_t m[64];
    uint32_t a,b,c,d,e,f,g,h,i,j,t1,t2;
    for (i = 0, j = 0; i < 16; i++, j += 4)
        m[i] = ((uint32_t)data[j] << 24) | ((uint32_t)data[j+1] << 16) |
               ((uint32_t)data[j+2] << 8) | (uint32_t)data[j+3];
    for ( ; i < 64; i++) {
        uint32_t s0 = SHA256_ROTR(m[i-15],7) ^ SHA256_ROTR(m[i-15],18) ^ (m[i-15] >> 3);
        uint32_t s1 = SHA256_ROTR(m[i-2],17) ^ SHA256_ROTR(m[i-2],19) ^ (m[i-2] >> 10);
        m[i] = m[i-16] + s0 + m[i-7] + s1;
    }
    a=ctx->state[0]; b=ctx->state[1]; c=ctx->state[2]; d=ctx->state[3];
    e=ctx->state[4]; f=ctx->state[5]; g=ctx->state[6]; h=ctx->state[7];
    for (i = 0; i < 64; i++) {
        uint32_t S1 = SHA256_ROTR(e,6) ^ SHA256_ROTR(e,11) ^ SHA256_ROTR(e,25);
        uint32_t ch = (e & f) ^ (~e & g);
        t1 = h + S1 + ch + k[i] + m[i];
        {
            uint32_t S0 = SHA256_ROTR(a,2) ^ SHA256_ROTR(a,13) ^ SHA256_ROTR(a,22);
            uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
            t2 = S0 + maj;
        }
        h=g; g=f; f=e; e=d+t1; d=c; c=b; b=a; a=t1+t2;
    }
    ctx->state[0]+=a; ctx->state[1]+=b; ctx->state[2]+=c; ctx->state[3]+=d;
    ctx->state[4]+=e; ctx->state[5]+=f; ctx->state[6]+=g; ctx->state[7]+=h;
}
static void sha256_init(struct sha256_ctx *ctx) {
    ctx->datalen = 0;
    ctx->bitlen = 0;
    ctx->state[0]=0x6a09e667; ctx->state[1]=0xbb67ae85; ctx->state[2]=0x3c6ef372; ctx->state[3]=0xa54ff53a;
    ctx->state[4]=0x510e527f; ctx->state[5]=0x9b05688c; ctx->state[6]=0x1f83d9ab; ctx->state[7]=0x5be0cd19;
}
static void sha256_update(struct sha256_ctx *ctx, const unsigned char data[], size_t len) {
    for (size_t i = 0; i < len; i++) {
        ctx->data[ctx->datalen] = data[i];
        ctx->datalen++;
        if (ctx->datalen == 64) {
            sha256_transform(ctx, ctx->data);
            ctx->datalen = 0;
        }
    }
    ctx->bitlen += (uint64_t)len * 8u;
}
static void sha256_final(struct sha256_ctx *ctx, unsigned char hash[32]) {
    uint32_t i = ctx->datalen;
    if (ctx->datalen < 56) {
        ctx->data[i++] = 0x80;
        while (i < 56) ctx->data[i++] = 0x00;
    } else {
        ctx->data[i++] = 0x80;
        while (i < 64) ctx->data[i++] = 0x00;
        sha256_transform(ctx, ctx->data);
        memset(ctx->data, 0, 56);
    }
    ctx->data[56] = (unsigned char)(ctx->bitlen >> 56);
    ctx->data[57] = (unsigned char)(ctx->bitlen >> 48);
    ctx->data[58] = (unsigned char)(ctx->bitlen >> 40);
    ctx->data[59] = (unsigned char)(ctx->bitlen >> 32);
    ctx->data[60] = (unsigned char)(ctx->bitlen >> 24);
    ctx->data[61] = (unsigned char)(ctx->bitlen >> 16);
    ctx->data[62] = (unsigned char)(ctx->bitlen >> 8);
    ctx->data[63] = (unsigned char)(ctx->bitlen);
    sha256_transform(ctx, ctx->data);
    for (uint32_t j = 0; j < 8; j++) {
        for (i = 0; i < 4; i++) {
            hash[j * 4 + i] = (unsigned char)((ctx->state[j] >> (24 - i * 8)) & 0xff);
        }
    }
}
static int sha256_of_path(const char *path, char hexout[65]) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    struct sha256_ctx ctx;
    sha256_init(&ctx);
    char buf[65536];
    int saved = 0;
    for (;;) {
        ssize_t r = read(fd, buf, sizeof(buf));
        if (r == 0) break;
        if (r < 0) {
            if (errno == EINTR) continue;
            saved = errno;
            break;
        }
        sha256_update(&ctx, (const unsigned char *)buf, (size_t)r);
    }
    close(fd);
    if (saved) { errno = saved; return -1; }
    unsigned char hash[32];
    sha256_final(&ctx, hash);
    static const char hexd[] = "0123456789abcdef";
    for (int i = 0; i < 32; i++) {
        hexout[i*2] = hexd[hash[i] >> 4];
        hexout[i*2+1] = hexd[hash[i] & 15];
    }
    hexout[64] = '\0';
    return 0;
}
static int mode_sha256_file(const char *path) {
    char hex[65];
    if (sha256_of_path(path, hex) < 0) { perror(path); return 1; }
    printf("%s\n", hex);
    return 0;
}
/* ---- File copy: FICLONE reflink first, then copy_file_range (syscall
 * directly, so the API-29 static build does not depend on a bionic
 * copy_file_range stub existing at that API level), then plain read/write
 * for filesystems/kernels where both are unavailable. ---- */
#ifndef FICLONE
#define FICLONE 0x40049409
#endif
#if defined(__NR_copy_file_range)
static ssize_t oneos_copy_file_range(int in, int out, size_t len) {
    return (ssize_t)syscall(__NR_copy_file_range, in, NULL, out, NULL, len, 0u);
}
#else
static ssize_t oneos_copy_file_range(int in, int out, size_t len) {
    (void)in; (void)out; (void)len; errno = ENOSYS; return -1;
}
#endif
static int copy_contents(int in, int out) {
    /* Reflink/clone the whole file if the filesystem supports it. On any
     * failure fall through: a failed FICLONE does not move either file
     * offset, but a partially-cloned dst could be sized out to the source
     * length, so rewind and truncate before the copying fallbacks. */
    if (ioctl(out, FICLONE, in) == 0) return 0;
    (void)lseek(in, 0, SEEK_SET);
    (void)lseek(out, 0, SEEK_SET);
    (void)ftruncate(out, 0);
    for (;;) {
        ssize_t r = oneos_copy_file_range(in, out, (size_t)1 << 20);
        if (r == 0) return 0;
        if (r > 0) continue;
        if (errno == EINTR) continue;
        break; /* fall back to read/write from the current offset */
    }
    char buf[65536];
    for (;;) {
        ssize_t r = read(in, buf, sizeof(buf));
        if (r == 0) return 0;
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (write_all(out, buf, (size_t)r) < 0) return -1;
    }
}
/* Copy src onto dst (created/truncated), preserving src's mode bits.
 * On failure errno is preserved and dst may be left partial. */
static int copy_file_path(const char *src, const char *dst) {
    int in = open(src, O_RDONLY | O_CLOEXEC);
    if (in < 0) return -1;
    struct stat st;
    if (fstat(in, &st) < 0) { int e = errno; close(in); errno = e; return -1; }
    int out = open(dst, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
    if (out < 0) { int e = errno; close(in); errno = e; return -1; }
    int saved = 0;
    if (copy_contents(in, out) < 0) saved = errno;
    else if (fchmod(out, st.st_mode & 07777) < 0) saved = errno;
    if (close(out) != 0 && !saved) saved = errno;
    close(in);
    if (saved) { errno = saved; return -1; }
    return 0;
}
/* ---- --binderfs-add: folded-in binderfs_add.c ioctl logic ---- */
struct oneos_binderfs_device {
    char name[256];
    unsigned int major;
    unsigned int minor;
};
#define ONEOS_BINDER_CTL_ADD _IOWR('b', 1, struct oneos_binderfs_device)
static int binderfs_add_mode(const char *dir, const char *name) {
    if (!name || !*name || strlen(name) >= sizeof(((struct oneos_binderfs_device *)0)->name)) {
        fprintf(stderr, "guest_root --binderfs-add: bad binder device name\n");
        return 2;
    }
    char control[1024];
    size_t dlen = strlen(dir);
    int n;
    if (dlen && dir[dlen-1] == '/') n = snprintf(control, sizeof(control), "%sbinder-control", dir);
    else n = snprintf(control, sizeof(control), "%s/binder-control", dir);
    if (n < 0 || (size_t)n >= sizeof(control)) {
        fprintf(stderr, "guest_root --binderfs-add: binderfs dir too long\n");
        return 2;
    }
    int fd = open(control, O_RDONLY | O_CLOEXEC);
    if (fd < 0) { perror(control); return 1; }
    struct oneos_binderfs_device dev;
    memset(&dev, 0, sizeof(dev));
    snprintf(dev.name, sizeof(dev.name), "%s", name);
    if (ioctl(fd, ONEOS_BINDER_CTL_ADD, &dev) < 0) {
        perror("BINDER_CTL_ADD");
        close(fd);
        return 1;
    }
    printf("%s %u:%u\n", dev.name, dev.major, dev.minor);
    close(fd);
    return 0;
}

/* ---- --plan: in-process TSV plan executor (see header comment) ---- */
struct plan_op {
    int lineno;
    char *line;       /* owned storage; fields[] point into it */
    char **fields;
    int nfields;
};
static void plan_op_free(struct plan_op *op) {
    free(op->line);
    free(op->fields);
    op->line = NULL;
    op->fields = NULL;
}
static const char *plan_op_name(const struct plan_op *op) {
    return op->nfields > 0 ? op->fields[0] : "-";
}
static const char *plan_op_path(const struct plan_op *op) {
    const char *name = plan_op_name(op);
    int idx = 1;
    if (!strcmp(name, "mount")) idx = 3;
    else if (!strcmp(name, "copy") || !strcmp(name, "symlink")) idx = 2;
    return (op->nfields > idx && op->fields[idx][0]) ? op->fields[idx] : "-";
}
static int parse_mode_octal(const char *s, mode_t *out) {
    if (!s || !*s) return -1;
    char *end = NULL;
    errno = 0;
    unsigned long v = strtoul(s, &end, 8);
    if (errno || !end || *end || v > 07777UL) return -1;
    *out = (mode_t)v;
    return 0;
}
static int parse_follow(const char *s, int *out) {
    if (s && !strcmp(s, "0")) { *out = 0; return 0; }
    if (s && !strcmp(s, "1")) { *out = 1; return 0; }
    return -1;
}
static int parse_id(const char *s, uid_t *out) {
    if (!s || !*s) return -1;
    char *end = NULL;
    errno = 0;
    long long v = strtoll(s, &end, 10);
    if (errno || !end || *end || v < -1 || v > 4294967295LL) return -1;
    *out = (v < 0) ? (uid_t)-1 : (uid_t)v;
    return 0;
}
static int parse_mount_flags(const char *s, unsigned long *out) {
    static const struct { const char *name; unsigned long flag; } table[] = {
        { "bind", MS_BIND }, { "rbind", MS_BIND | MS_REC },
        { "ro", MS_RDONLY }, { "rw", 0 },
        { "nosuid", MS_NOSUID }, { "nodev", MS_NODEV }, { "noexec", MS_NOEXEC },
        { "remount", MS_REMOUNT },
        { "private", MS_PRIVATE }, { "rprivate", MS_PRIVATE | MS_REC },
        { "slave", MS_SLAVE }, { "rslave", MS_SLAVE | MS_REC },
        { "shared", MS_SHARED }, { "rshared", MS_SHARED | MS_REC },
        { "unbindable", MS_UNBINDABLE }, { "runbindable", MS_UNBINDABLE | MS_REC },
    };
    unsigned long flags = 0;
    *out = 0;
    if (!s || !strcmp(s, "-") || !strcmp(s, "0")) return 0;
    char *copy = strdup(s);
    if (!copy) return -1;
    char *save = NULL;
    char *tok = strtok_r(copy, ",", &save);
    int bad = !tok;
    while (tok && !bad) {
        size_t i;
        int found = 0;
        for (i = 0; i < sizeof(table) / sizeof(table[0]); i++) {
            if (!strcmp(tok, table[i].name)) { flags |= table[i].flag; found = 1; break; }
        }
        if (!found) bad = 1;
        tok = strtok_r(NULL, ",", &save);
    }
    free(copy);
    if (bad) return -1;
    *out = flags;
    return 0;
}
/* Execute one op. Returns 0 on success, -1 on failure with errno set. */
static int exec_plan_op(const struct plan_op *op) {
    const char *name = plan_op_name(op);
    char **f = op->fields;
    int nf = op->nfields;
    if (!strcmp(name, "mount")) {
        if (nf < 4 || nf > 6) { errno = EINVAL; return -1; }
        const char *fstype = !strcmp(f[1], "-") ? NULL : f[1];
        const char *src = !strcmp(f[2], "-") ? "" : f[2];
        unsigned long flags = 0;
        if (parse_mount_flags(nf > 4 ? f[4] : "-", &flags) < 0) { errno = EINVAL; return -1; }
        const char *data = (nf > 5 && strcmp(f[5], "-")) ? f[5] : NULL;
        return mount(src, f[3], fstype, flags, data) < 0 ? -1 : 0;
    }
    if (!strcmp(name, "umount")) {
        if (nf < 2 || nf > 3) { errno = EINVAL; return -1; }
        const char *how = nf > 2 ? f[2] : "-";
        int fl = 0;
        if (!strcmp(how, "-")) fl = 0;
        else if (!strcmp(how, "detach")) fl = MNT_DETACH;
        else if (!strcmp(how, "force")) fl = MNT_FORCE;
        else { errno = EINVAL; return -1; }
        return umount2(f[1], fl) < 0 ? -1 : 0;
    }
    if (!strcmp(name, "mkdir")) {
        mode_t mode;
        if (nf != 3 || parse_mode_octal(f[2], &mode) < 0) { errno = EINVAL; return -1; }
        return mkdir(f[1], mode) < 0 ? -1 : 0;
    }
    if (!strcmp(name, "chmod")) {
        mode_t mode;
        int follow;
        if (nf != 4 || parse_mode_octal(f[2], &mode) < 0 || parse_follow(f[3], &follow) < 0) { errno = EINVAL; return -1; }
        return fchmodat(AT_FDCWD, f[1], mode, follow ? 0 : AT_SYMLINK_NOFOLLOW) < 0 ? -1 : 0;
    }
    if (!strcmp(name, "chown")) {
        uid_t uid, gid;
        int follow;
        if (nf != 5 || parse_id(f[2], &uid) < 0 || parse_id(f[3], &gid) < 0 || parse_follow(f[4], &follow) < 0) { errno = EINVAL; return -1; }
        return fchownat(AT_FDCWD, f[1], uid, gid, follow ? 0 : AT_SYMLINK_NOFOLLOW) < 0 ? -1 : 0;
    }
    if (!strcmp(name, "chcon")) {
        int follow;
        if (nf != 4 || parse_follow(f[3], &follow) < 0) { errno = EINVAL; return -1; }
        int r = follow ? setxattr(f[1], "security.selinux", f[2], strlen(f[2]), 0)
                       : lsetxattr(f[1], "security.selinux", f[2], strlen(f[2]), 0);
        return r < 0 ? -1 : 0;
    }
    if (!strcmp(name, "symlink")) {
        if (nf != 3) { errno = EINVAL; return -1; }
        return symlink(f[1], f[2]) < 0 ? -1 : 0;
    }
    if (!strcmp(name, "copy")) {
        if (nf != 3) { errno = EINVAL; return -1; }
        return copy_file_path(f[1], f[2]);
    }
    errno = EINVAL;
    return -1;
}
struct plan_batch_ctx {
    struct plan_op *ops;
    int *results;
    int *errs;
};
struct plan_worker_arg {
    struct plan_batch_ctx *ctx;
    int start, end;
};
static void *plan_worker(void *arg) {
    struct plan_worker_arg *a = (struct plan_worker_arg *)arg;
    for (int i = a->start; i < a->end; i++) {
        errno = 0;
        int r = exec_plan_op(&a->ctx->ops[i]);
        a->ctx->results[i] = r;
        a->ctx->errs[i] = r < 0 ? (errno ? errno : EIO) : 0;
    }
    return NULL;
}
/* Run ops[0..n): in parallel chunks of up to 8 threads if parallel and
 * n > 1 (failed ops then get one sequential retry), else sequentially.
 * Failures are reported to stderr in line order. */
static void plan_flush(struct plan_op *ops, int n, int parallel, int *failures) {
    if (n <= 0) return;
    int *results = calloc((size_t)n, sizeof(int));
    int *errs = calloc((size_t)n, sizeof(int));
    if (!results || !errs) {
        free(results); free(errs);
        for (int i = 0; i < n; i++) {
            errno = 0;
            if (exec_plan_op(&ops[i]) < 0) {
                int e = errno ? errno : EIO;
                fprintf(stderr, "FAIL %d %s %s %s\n", ops[i].lineno, plan_op_name(&ops[i]), plan_op_path(&ops[i]), strerror(e));
                (*failures)++;
            }
        }
        return;
    }
    struct plan_batch_ctx ctx = { ops, results, errs };
    if (parallel && n > 1) {
        int nthreads = n < 8 ? n : 8;
        int chunk = (n + nthreads - 1) / nthreads;
        pthread_t tids[8];
        struct plan_worker_arg args[8];
        int started[8] = {0};
        for (int t = 0; t < nthreads; t++) {
            args[t].ctx = &ctx;
            args[t].start = t * chunk;
            args[t].end = args[t].start + chunk;
            if (args[t].end > n) args[t].end = n;
            if (args[t].start >= args[t].end) continue;
            if (pthread_create(&tids[t], NULL, plan_worker, &args[t]) == 0) started[t] = 1;
            else plan_worker(&args[t]); /* thread spawn failed: run inline */
        }
        for (int t = 0; t < nthreads; t++)
            if (started[t]) pthread_join(tids[t], NULL);
        /* One sequential retry of the failures: removes scheduling races
         * between ops the plan treats as independent when a barrier ended
         * the batch, without hiding a genuinely failing op (reported once,
         * with the retry's errno, below). */
        for (int i = 0; i < n; i++) {
            if (results[i] < 0) {
                errno = 0;
                int r = exec_plan_op(&ops[i]);
                results[i] = r;
                errs[i] = r < 0 ? (errno ? errno : EIO) : 0;
            }
        }
    } else {
        struct plan_worker_arg all = { &ctx, 0, n };
        plan_worker(&all);
    }
    for (int i = 0; i < n; i++) {
        if (results[i] < 0) {
            fprintf(stderr, "FAIL %d %s %s %s\n", ops[i].lineno, plan_op_name(&ops[i]), plan_op_path(&ops[i]),
                    strerror(errs[i] ? errs[i] : EIO));
            (*failures)++;
        }
    }
    free(results);
    free(errs);
}
static int split_plan_line(char *line, char ***out_fields, int *out_n) {
    int count = 1;
    for (const char *p = line; *p; p++) if (*p == '\t') count++;
    char **fields = malloc((size_t)count * sizeof(char *));
    if (!fields) return -1;
    int n = 0;
    fields[n++] = line;
    for (char *p = line; *p; p++) {
        if (*p == '\t') { *p = '\0'; fields[n++] = p + 1; }
    }
    *out_fields = fields;
    *out_n = n;
    return 0;
}
static int run_plan_file(const char *path) {
    FILE *f = fopen(path, "re");
    if (!f) { perror(path); return 1; }
    struct plan_op *batch = NULL;
    int batch_n = 0, batch_cap = 0;
    int failures = 0;
    int barrier_seen = 0;
    int setup_error = 0;
    char *line = NULL;
    size_t linecap = 0;
    ssize_t len;
    int lineno = 0;
    while ((len = getline(&line, &linecap, f)) >= 0) {
        lineno++;
        while (len > 0 && (line[len-1] == '\n' || line[len-1] == '\r')) line[--len] = '\0';
        const char *scan = line;
        while (*scan == ' ' || *scan == '\t') scan++;
        if (*scan == '\0' || *scan == '#') continue;
        /* Split an owned copy: the getline buffer is reused next line, and
         * splitting replaces tabs with NULs, so it must not be split first. */
        char *owned = strdup(line);
        char **fields = NULL;
        int nfields = 0;
        if (!owned || split_plan_line(owned, &fields, &nfields) < 0) {
            free(owned);
            setup_error = 1;
            break;
        }
        if (nfields > 0 && !strcmp(fields[0], "barrier")) {
            plan_flush(batch, batch_n, 1, &failures);
            for (int i = 0; i < batch_n; i++) plan_op_free(&batch[i]);
            batch_n = 0;
            barrier_seen = 1;
            free(owned);
            free(fields);
            continue;
        }
        if (batch_n == batch_cap) {
            int next = batch_cap ? batch_cap * 2 : 32;
            struct plan_op *grown = realloc(batch, (size_t)next * sizeof(*grown));
            if (!grown) { free(owned); free(fields); setup_error = 1; break; }
            batch = grown;
            batch_cap = next;
        }
        batch[batch_n].lineno = lineno;
        batch[batch_n].line = owned;
        batch[batch_n].fields = fields;
        batch[batch_n].nfields = nfields;
        batch_n++;
    }
    if (ferror(f) && !setup_error) { perror(path); setup_error = 1; }
    if (!setup_error) {
        plan_flush(batch, batch_n, barrier_seen, &failures);
    } else {
        /* Report the accumulated batch as failed rather than dropping it. */
        for (int i = 0; i < batch_n; i++) {
            fprintf(stderr, "FAIL %d %s %s %s\n", batch[i].lineno, plan_op_name(&batch[i]), plan_op_path(&batch[i]), strerror(ENOMEM));
            failures++;
        }
    }
    for (int i = 0; i < batch_n; i++) plan_op_free(&batch[i]);
    free(batch);
    free(line);
    fclose(f);
    if (setup_error) return 1;
    return failures ? 1 : 0;
}

/* ---- --copy-patch ---- */
static int hexval(int c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}
/* "-" decodes to zero bytes; otherwise s must be non-empty even-length hex. */
static int parse_hex_bytes(const char *s, unsigned char **out, size_t *outlen) {
    *out = NULL;
    *outlen = 0;
    if (!strcmp(s, "-")) return 0;
    size_t n = strlen(s);
    if (!n || (n & 1)) return -1;
    unsigned char *buf = malloc(n / 2);
    if (!buf) return -1;
    for (size_t i = 0; i < n; i += 2) {
        int hi = hexval((unsigned char)s[i]);
        int lo = hexval((unsigned char)s[i+1]);
        if (hi < 0 || lo < 0) { free(buf); return -1; }
        buf[i/2] = (unsigned char)((hi << 4) | lo);
    }
    *out = buf;
    *outlen = n / 2;
    return 0;
}
/* Returns 1 if len bytes were read at off, 0 on short read (EOF), -1 on error. */
static int pread_full(int fd, unsigned char *buf, size_t len, uint64_t off) {
    size_t done = 0;
    while (done < len) {
        ssize_t r = pread(fd, buf + done, len - done, (off_t)(off + done));
        if (r == 0) return 0;
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        done += (size_t)r;
    }
    return 1;
}
static int pwrite_full(int fd, const unsigned char *buf, size_t len, uint64_t off) {
    size_t done = 0;
    while (done < len) {
        ssize_t r = pwrite(fd, buf + done, len - done, (off_t)(off + done));
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) { errno = EIO; return -1; }
        done += (size_t)r;
    }
    return 0;
}
static int copy_patch_mode(const char *src, const char *dst, const char *specfile) {
    /* Same file (identical path string, as guest_prepare patchers that patch
     * $2 in place call it, or the same inode via another path): skip the
     * copy and patch in place. In-place failures preserve dst instead of
     * unlinking below: the file being patched is the caller's own. */
    int inplace = !strcmp(src, dst);
    struct stat sst, dstst;
    if (!inplace && stat(src, &sst) == 0 && stat(dst, &dstst) == 0 &&
        sst.st_dev == dstst.st_dev && sst.st_ino == dstst.st_ino) inplace = 1;
    if (!inplace && copy_file_path(src, dst) < 0) {
        fprintf(stderr, "copy-patch: copy %s -> %s: %s\n", src, dst, strerror(errno));
        if (!inplace) unlink(dst);
        return 1;
    }
    int fd = open(dst, O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        fprintf(stderr, "copy-patch: %s: %s\n", dst, strerror(errno));
        if (!inplace) unlink(dst);
        return 1;
    }
    FILE *spec = fopen(specfile, "re");
    if (!spec) {
        fprintf(stderr, "copy-patch: %s: %s\n", specfile, strerror(errno));
        close(fd);
        if (!inplace) unlink(dst);
        return 1;
    }
    char *line = NULL;
    size_t linecap = 0;
    ssize_t len;
    int lineno = 0;
    int rc = 0;
    while (rc == 0 && (len = getline(&line, &linecap, spec)) >= 0) {
        lineno++;
        char *save = NULL;
        char *tok_offset = strtok_r(line, " \t\r\n", &save);
        if (!tok_offset || tok_offset[0] == '#') continue;
        char *tok_expected = strtok_r(NULL, " \t\r\n", &save);
        char *tok_new = strtok_r(NULL, " \t\r\n", &save);
        char *extra = strtok_r(NULL, " \t\r\n", &save);
        unsigned char *expected = NULL, *newbytes = NULL;
        size_t expected_len = 0, new_len = 0;
        char *end = NULL;
        errno = 0;
        unsigned long long offset = tok_expected && tok_new && !extra ? strtoull(tok_offset, &end, 16) : 0;
        if (!tok_expected || !tok_new || extra || errno || !end || *end || offset > 0x7fffffffffffffffULL ||
            parse_hex_bytes(tok_expected ? tok_expected : "-", &expected, &expected_len) < 0 ||
            parse_hex_bytes(tok_new, &newbytes, &new_len) < 0) {
            fprintf(stderr, "copy-patch: %s:%d: bad spec line\n", specfile, lineno);
            free(expected); free(newbytes);
            rc = 1;
            break;
        }
        if (expected_len > 0) {
            unsigned char *actual = malloc(expected_len);
            if (!actual) {
                fprintf(stderr, "copy-patch: %s:%d: %s\n", specfile, lineno, strerror(ENOMEM));
                free(expected); free(newbytes);
                rc = 1;
                break;
            }
            int pr = pread_full(fd, actual, expected_len, offset);
            int mismatch = pr == 0 || (pr == 1 && memcmp(actual, expected, expected_len) != 0);
            int saved = errno;
            free(actual);
            if (pr < 0 && !mismatch) {
                fprintf(stderr, "copy-patch: %s:%d: pread %s: %s\n", specfile, lineno, dst, strerror(saved));
                free(expected); free(newbytes);
                rc = 1;
                break;
            }
            if (mismatch) {
                fprintf(stderr, "copy-patch: %s:%d: mismatch at offset %llx in %s\n",
                        specfile, lineno, offset, dst);
                free(expected); free(newbytes);
                rc = 2;
                break;
            }
        }
        if (new_len > 0 && pwrite_full(fd, newbytes, new_len, offset) < 0) {
            fprintf(stderr, "copy-patch: %s:%d: pwrite %s: %s\n", specfile, lineno, dst, strerror(errno));
            free(expected); free(newbytes);
            rc = 1;
            break;
        }
        free(expected);
        free(newbytes);
    }
    if (rc == 0 && ferror(spec)) {
        fprintf(stderr, "copy-patch: %s: %s\n", specfile, strerror(errno));
        rc = 1;
    }
    free(line);
    fclose(spec);
    close(fd);
    if (rc != 0) {
        if (!inplace) unlink(dst);
        return rc;
    }
    char hex[65];
    if (sha256_of_path(dst, hex) < 0) {
        fprintf(stderr, "copy-patch: %s: %s\n", dst, strerror(errno));
        if (!inplace) unlink(dst);
        return 1;
    }
    printf("%s\n", hex);
    return 0;
}
/* ---- --recv-batch ---- */
/* Returns bytes read (short only at EOF), -1 on error. Each read()
 * requests exactly the remaining count, so a pipe is never over-read
 * (the failure mode of shell dd/head framing on this stream). */
static int rb_read_full(unsigned char *buf, size_t len) {
    size_t done = 0;
    while (done < len) {
        ssize_t r = read(0, buf + done, len - done);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) break;
        done += (size_t)r;
    }
    return (int)done;
}
/* Copy a fixed-width space-padded field to out (NUL-terminated, trimmed). */
static void rb_field(char *out, size_t outsz, const unsigned char *field, size_t flen) {
    size_t start = 0, end = flen;
    while (start < end && field[start] == ' ') start++;
    while (end > start && field[end - 1] == ' ') end--;
    size_t n = end - start;
    if (n >= outsz) n = outsz - 1;
    memcpy(out, field + start, n);
    out[n] = '\0';
}
static int rb_name_ok(const char *name, char (*manifest)[81], int nmanifest) {
    size_t len = strlen(name);
    if (!len || len > 80 || name[0] == '.') return 0;
    if (strchr(name, '/') || !strcmp(name, "..")) return 0;
    for (int i = 0; i < nmanifest; i++) {
        if (!strcmp(name, manifest[i])) return 1;
    }
    return 0;
}
static int rb_bad(const char *name, const char *reason) {
    printf("BAD %s %s\n", name, reason);
    fflush(stdout);
    return 2;
}
static int recv_batch_mode(const char *partdir, const char *manifest_path) {
    /* Manifest: one allowed basename per line. */
    static char manifest[4096][81];
    int nmanifest = 0;
    FILE *mf = fopen(manifest_path, "re");
    if (!mf) {
        fprintf(stderr, "recv-batch: manifest %s: %s\n", manifest_path, strerror(errno));
        return 1;
    }
    char line[256];
    while (fgets(line, sizeof(line), mf)) {
        size_t n = strlen(line);
        while (n && (line[n - 1] == '\n' || line[n - 1] == '\r' || line[n - 1] == ' ')) line[--n] = '\0';
        if (!n) continue;
        if (nmanifest >= 4096 || n > 80) {
            fclose(mf);
            fprintf(stderr, "recv-batch: manifest too large or name too long\n");
            return 1;
        }
        memcpy(manifest[nmanifest], line, n + 1);
        nmanifest++;
    }
    fclose(mf);
    unsigned char hdr[160];
    unsigned char *buf = malloc(65536);
    if (!buf) return 1;
    for (;;) {
        int got = rb_read_full(hdr, sizeof(hdr));
        if (got == 0) break; /* clean EOF */
        if (got < 0) {
            fprintf(stderr, "recv-batch: read header: %s\n", strerror(errno));
            free(buf);
            return 1;
        }
        if (got < (int)sizeof(hdr)) {
            free(buf);
            return rb_bad("-", "hdr");
        }
        char bytes_s[17], sha_s[65], name[81];
        rb_field(bytes_s, sizeof(bytes_s), hdr, 16);
        rb_field(sha_s, sizeof(sha_s), hdr + 16, 64);
        rb_field(name, sizeof(name), hdr + 80, 80);
        unsigned long long total = 0;
        int bad_bytes = !bytes_s[0];
        for (const char *p = bytes_s; *p && !bad_bytes; p++) {
            if (*p < '0' || *p > '9') bad_bytes = 1;
        }
        if (!bad_bytes) {
            errno = 0;
            char *end = NULL;
            total = strtoull(bytes_s, &end, 10);
            if (errno || !end || *end || total > 268435456ULL) bad_bytes = 1;
        }
        int bad_sha = strlen(sha_s) != 64;
        for (int i = 0; sha_s[i] && !bad_sha; i++) {
            if (hexval((unsigned char)sha_s[i]) < 0) bad_sha = 1;
        }
        if (bad_bytes || bad_sha) {
            free(buf);
            return rb_bad(name[0] ? name : "-", "hdr");
        }
        if (!strcmp(name, "system.raw") || !rb_name_ok(name, manifest, nmanifest)) {
            free(buf);
            return rb_bad(name[0] ? name : "-", "name");
        }
        struct statvfs sv;
        if (statvfs(partdir, &sv) == 0) {
            unsigned long long free_bytes = (unsigned long long)sv.f_bavail * (unsigned long long)sv.f_frsize;
            if (free_bytes < total + 1073741824ULL) {
                free(buf);
                return rb_bad(name, "space");
            }
        }
        char path[1024];
        if (snprintf(path, sizeof(path), "%s/%s.part", partdir, name) >= (int)sizeof(path)) {
            free(buf);
            return rb_bad(name, "name");
        }
        int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
        if (fd < 0) {
            fprintf(stderr, "recv-batch: %s: %s\n", path, strerror(errno));
            free(buf);
            return 1;
        }
        struct sha256_ctx ctx;
        sha256_init(&ctx);
        unsigned long long remaining = total;
        int rc = 0;
        while (remaining) {
            size_t want = remaining > 65536 ? 65536 : (size_t)remaining;
            int r = rb_read_full(buf, want);
            if (r < 0) {
                fprintf(stderr, "recv-batch: read %s: %s\n", name, strerror(errno));
                close(fd);
                unlink(path);
                free(buf);
                return 1;
            }
            if ((size_t)r != want) {
                (void)rb_bad(name, "short");
                close(fd);
                unlink(path);
                rc = 2;
                break;
            }
            sha256_update(&ctx, buf, want);
            if (write_all(fd, buf, want) < 0) {
                (void)rb_bad(name, "write");
                close(fd);
                unlink(path);
                rc = 2;
                break;
            }
            remaining -= want;
        }
        if (rc) {
            free(buf);
            return rc;
        }
        if (close(fd) < 0) {
            unlink(path);
            free(buf);
            return rb_bad(name, "write");
        }
        unsigned char digest[32];
        char hex[65];
        sha256_final(&ctx, digest);
        for (int i = 0; i < 32; i++) sprintf(hex + i * 2, "%02x", digest[i]);
        hex[64] = '\0';
        int sha_bad = 0;
        for (int i = 0; i < 64; i++) {
            char c = sha_s[i];
            if (c >= 'A' && c <= 'F') c = (char)(c - 'A' + 'a');
            if (c != hex[i]) sha_bad = 1;
        }
        if (sha_bad) {
            unlink(path);
            free(buf);
            return rb_bad(name, "sha");
        }
        printf("OK %s %s\n", hex, name);
        fflush(stdout);
    }
    free(buf);
    return 0;
}

/* ---- --bpf-batch ----
 * The standalone oneos_bpf_ringbuf implementation is included (its main is
 * suppressed) and driven through its refactored dispatch function, so the
 * batch and the standalone binary share one implementation. The
 * __has_include fallback keeps this single file compilable on its own
 * (e.g. a harness that copies guest_root.c somewhere without its sibling):
 * there the batch mode simply reports unavailable. */
#if defined(__has_include) && __has_include("oneos_bpf_ringbuf.c")
#define ONEOS_BPF_HAVE_IMPL 1
#define ONEOS_BPF_NO_MAIN 1
#include "oneos_bpf_ringbuf.c"
#else
#define ONEOS_BPF_HAVE_IMPL 0
static int oneos_bpf_ringbuf_dispatch(int argc, char **argv) {
    (void)argc; (void)argv;
    fprintf(stderr, "oneos_bpf_ringbuf: unavailable in standalone guest_root build\n");
    return 1;
}
static void raise_memlock(void) {}
#endif
static int bpf_batch_mode(const char *specfile) {
    FILE *f = fopen(specfile, "re");
    if (!f) { perror(specfile); return 1; }
    raise_memlock(); /* once for the whole batch (no-op stub if standalone) */
    char *line = NULL;
    size_t linecap = 0;
    ssize_t len;
    int any = 0;
    while ((len = getline(&line, &linecap, f)) >= 0) {
        char *tokens[64];
        int ntok = 0;
        char *save = NULL;
        char *tok = strtok_r(line, " \t\r\n", &save);
        if (!tok || tok[0] == '#') continue;
        int too_many = 0;
        while (tok) {
            if (ntok >= 64) { too_many = 1; break; }
            tokens[ntok++] = tok;
            tok = strtok_r(NULL, " \t\r\n", &save);
        }
        if (too_many) {
            fprintf(stderr, "bpf-batch: %s: line too long\n", specfile);
            any = 1;
            continue;
        }
        char *argv[66];
        argv[0] = (char *)"oneos_bpf_ringbuf";
        for (int i = 0; i < ntok; i++) argv[i+1] = tokens[i];
        argv[ntok+1] = NULL;
        if (oneos_bpf_ringbuf_dispatch(ntok + 1, argv) != 0) any = 1;
    }
    free(line);
    fclose(f);
    return any ? 1 : 0;
}

/* ---- --sample-read: sampled pread of NUL-delimited paths from stdin ----
 * For check_host_apex.sh (find ... -print0 | guest_root --sample-read):
 * probe that APEX files are still readable without reading them whole.
 * Regular files at least 192 KiB get up to three 64 KiB pread windows
 * (start, middle, end); smaller files are read whole sequentially in
 * 64 KiB chunks (which also subsumes the first-4-KiB metadata check).
 * Window offsets are aligned down to 4 KiB so the reads stay legal with
 * O_DIRECT on odd-sized files; the expected length of a window is always
 * min(64 KiB, size-offset) from the fstat size, so a short pread where the
 * size promised more is a failure. If O_DIRECT sampling fails with EINVAL
 * (alignment rejected by a filesystem) the file is retried once plain.
 * Paths whose sample fails are printed to stdout, one per line. */
#define SAMPLE_WINDOW 65536u
#define SAMPLE_SMALL_LIMIT (192u * 1024u)
static int sample_with_fd(int fd, uint64_t size, unsigned char *buf) {
    if (size == 0) return 0;
    if (size < SAMPLE_SMALL_LIMIT) {
        for (uint64_t off = 0; off < size; ) {
            uint64_t want = size - off;
            if (want > SAMPLE_WINDOW) want = SAMPLE_WINDOW;
            int r = pread_full(fd, buf, (size_t)want, off);
            if (r < 0) return -1;
            if (r == 0) { errno = EIO; return -1; }
            off += want;
        }
        return 0;
    }
    uint64_t offs[3];
    offs[0] = 0;
    offs[1] = (size / 2) & ~(uint64_t)4095;
    offs[2] = (size > SAMPLE_WINDOW ? size - SAMPLE_WINDOW : 0) & ~(uint64_t)4095;
    for (int i = 0; i < 3; i++) {
        uint64_t off = offs[i];
        if (off >= size) continue;
        uint64_t want = size - off;
        if (want > SAMPLE_WINDOW) want = SAMPLE_WINDOW;
        int r = pread_full(fd, buf, (size_t)want, off);
        if (r < 0) return -1;
        if (r == 0) { errno = EIO; return -1; }
    }
    return 0;
}
/* 1 = ok (or skipped: not a regular file), 0 = failure. stat() follows
 * symlinks; a stat failure (missing, dangling symlink, vanished mid-list)
 * is a failure, a non-regular file that stats fine is skipped silently. */
static int sample_check_path(const char *path, unsigned char *buf) {
    struct stat st;
    if (stat(path, &st) != 0) return 0;
    if (!S_ISREG(st.st_mode)) return 1;
    int direct = 1;
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_DIRECT);
    if (fd < 0) {
        if (errno != EINVAL) return 0;
        direct = 0;
        fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0) return 0;
    }
    struct stat fst;
    if (fstat(fd, &fst) != 0) { close(fd); return 0; }
    if (!S_ISREG(fst.st_mode)) { close(fd); return 1; }
    uint64_t size = fst.st_size > 0 ? (uint64_t)fst.st_size : 0;
    int r = sample_with_fd(fd, size, buf);
    int saved = errno;
    if (r < 0 && direct && saved == EINVAL) {
        close(fd);
        fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0) return 0;
        if (fstat(fd, &fst) != 0) { close(fd); return 0; }
        if (!S_ISREG(fst.st_mode)) { close(fd); return 1; }
        size = fst.st_size > 0 ? (uint64_t)fst.st_size : 0;
        r = sample_with_fd(fd, size, buf);
    }
    close(fd);
    return r == 0;
}
static int sample_read_mode(void) {
    unsigned char *buf = NULL;
    if (posix_memalign((void **)&buf, 4096, SAMPLE_WINDOW) != 0 || !buf) {
        fprintf(stderr, "guest_root --sample-read: cannot allocate sample buffer\n");
        return 2;
    }
    char *pending = NULL;
    size_t plen = 0, pcap = 0;
    int failures = 0;
    int io_error = 0;
    int stdout_error = 0;
    char chunk[8192];
    for (;;) {
        ssize_t r = read(STDIN_FILENO, chunk, sizeof(chunk));
        if (r == 0) break;
        if (r < 0) {
            if (errno == EINTR) continue;
            perror("guest_root --sample-read: stdin");
            io_error = 1;
            break;
        }
        if (plen + (size_t)r + 1 > pcap) {
            size_t need = plen + (size_t)r + 1;
            size_t next = pcap ? pcap : 8192;
            while (next < need) next *= 2;
            char *grown = realloc(pending, next);
            if (!grown) {
                fprintf(stderr, "guest_root --sample-read: cannot allocate path buffer\n");
                io_error = 1;
                break;
            }
            pending = grown;
            pcap = next;
        }
        memcpy(pending + plen, chunk, (size_t)r);
        plen += (size_t)r;
        char *nul;
        while ((nul = memchr(pending, '\0', plen)) != NULL) {
            size_t toklen = (size_t)(nul - pending);
            if (toklen > 0 && !sample_check_path(pending, buf)) {
                if (fputs(pending, stdout) == EOF || fputc('\n', stdout) == EOF) stdout_error = 1;
                failures++;
            }
            size_t used = toklen + 1;
            memmove(pending, pending + used, plen - used);
            plen -= used;
        }
    }
    if (!io_error && plen > 0) {
        /* Trailing unterminated final path: pcap always has room for the
         * NUL (growth above reserves plen+1). */
        pending[plen] = '\0';
        if (!sample_check_path(pending, buf)) {
            if (fputs(pending, stdout) == EOF || fputc('\n', stdout) == EOF) stdout_error = 1;
            failures++;
        }
    }
    free(pending);
    free(buf);
    if (io_error || stdout_error) return 2;
    if (fflush(stdout) != 0 || ferror(stdout)) {
        perror("guest_root --sample-read: stdout");
        return 2;
    }
    return failures ? 1 : 0;
}

/* ---- --prop-broker / --prop-seed: property_broker v2, included with its
 * main suppressed (same __has_include standalone fallback as --bpf-batch).
 * ---- */
#if defined(__has_include) && __has_include("property_broker.c")
#define PROPERTY_BROKER_NO_MAIN 1
#include "property_broker.c"
#else
static int property_broker_main(int argc, char **argv) {
    (void)argc; (void)argv;
    fprintf(stderr, "property_broker: unavailable in standalone guest_root build\n");
    return 1;
}
#endif

int main(int argc,char **argv) {
    signal(SIGPIPE,SIG_IGN);
    if(argc==2&&!strcmp(argv[1],"--daemon")){
        if(getuid()!=0)return 1;umask(077);unlink(SOCK);
        int s=socket(AF_UNIX,SOCK_SEQPACKET|SOCK_CLOEXEC,0);struct sockaddr_un a={.sun_family=AF_UNIX};strcpy(a.sun_path,SOCK);
        if(s<0||bind(s,(struct sockaddr*)&a,sizeof(a))||chmod(SOCK,0666)||listen(s,16)){perror("guest root daemon");return 1;}
        signal(SIGCHLD,reap);serve(s);return 0;
    }
    if(argc==3&&!strcmp(argv[1],"--unpack"))return unpack(argv[2]);
    if(argc==2&&!strcmp(argv[1],"--host-audit"))return host_audit();
    if(argc>=3&&!strcmp(argv[1],"--guard-exec"))return getuid()?1:guard_exec(argv+2);
    if(argc==2&&!strcmp(argv[1],"--launch"))return getuid()?1:launch();
    if(argc==2&&!strcmp(argv[1],"--oneos-info"))return client(INFO,"");
    if(argc==2&&!strcmp(argv[1],"--oneos-list"))return client(LIST,"");
    if(argc==3&&!strcmp(argv[1],"--oneos-grant"))return client(GRANT,argv[2]);
    if(argc==3&&!strcmp(argv[1],"--oneos-revoke"))return client(REVOKE,argv[2]);
    if(argc==2&&(!strcmp(argv[1],"-v")||!strcmp(argv[1],"--version"))){puts("OneOS guest root prototype 1");return 0;}
    if(argc==2&&!strcmp(argv[1],"-V")){puts("1");return 0;}
    if(argc>=2&&(!strcmp(argv[1],"-mm")||!strcmp(argv[1],"-M")||!strcmp(argv[1],"--mount-master"))){argc--;argv++;}
    if(argc>=2&&!strcmp(argv[1],"--binderfs-add")){
        if(argc!=4){fprintf(stderr,"Usage: guest_root --binderfs-add <binderfs_dir> <name>\n");return 2;}
        return binderfs_add_mode(argv[2],argv[3]);
    }
    if(argc>=2&&!strcmp(argv[1],"--plan")){
        if(argc!=3){fprintf(stderr,"Usage: guest_root --plan <file>\n");return 2;}
        return run_plan_file(argv[2]);
    }
    if(argc>=2&&!strcmp(argv[1],"--copy-patch")){
        if(argc!=5){fprintf(stderr,"Usage: guest_root --copy-patch <src> <dst> <specfile>\n");return 2;}
        return copy_patch_mode(argv[2],argv[3],argv[4]);
    }
    if(argc>=2&&!strcmp(argv[1],"--recv-batch")){
        if(argc!=4){fprintf(stderr,"Usage: guest_root --recv-batch <partdir> <manifest>\n");return 2;}
        return recv_batch_mode(argv[2],argv[3]);
    }
    if(argc>=2&&!strcmp(argv[1],"--bpf-batch")){
        if(argc!=3){fprintf(stderr,"Usage: guest_root --bpf-batch <specfile>\n");return 2;}
        return bpf_batch_mode(argv[2]);
    }
    if(argc>=2&&!strcmp(argv[1],"--sha256")){
        if(argc!=3){fprintf(stderr,"Usage: guest_root --sha256 <file>\n");return 2;}
        return mode_sha256_file(argv[2]);
    }
    if(argc>=2&&!strcmp(argv[1],"--sample-read")){
        if(argc!=2){fprintf(stderr,"Usage: guest_root --sample-read < paths.nul\n");return 2;}
        return sample_read_mode();
    }
    if(argc>=2&&!strcmp(argv[1],"--prop-broker")){
        if(argc<4){fprintf(stderr,"Usage: guest_root --prop-broker <socket> <area_dir> [forward_socket|-] [contexts_file ...]\n");return 2;}
        char **fake=malloc((size_t)argc*sizeof(char *));
        if(!fake)return 1;
        fake[0]=argv[0];
        for(int i=2;i<argc;i++)fake[i-1]=argv[i];
        int rc=property_broker_main(argc-1,fake);
        free(fake);
        return rc;
    }
    if(argc>=2&&!strcmp(argv[1],"--prop-seed")){
        if(argc<4){fprintf(stderr,"Usage: guest_root --prop-seed <area_dir> <key=value-file> [contexts_file ...]\n");return 2;}
        char **fake=malloc((size_t)argc*sizeof(char *));
        if(!fake)return 1;
        fake[0]=argv[0];fake[1]="--seed";
        for(int i=2;i<argc;i++)fake[i]=argv[i];
        int rc=property_broker_main(argc,fake);
        free(fake);
        return rc;
    }
    if(argc==1)return client(RUN,"");
    if(argc==3&&!strcmp(argv[1],"-c"))return client(RUN,argv[2]);
    if(argc==4&&(!strcmp(argv[1],"0")||!strcmp(argv[1],"root"))&&!strcmp(argv[2],"-c"))return client(RUN,argv[3]);
    fprintf(stderr,"Usage: su [-c command] | --oneos-list | --oneos-grant package | --oneos-revoke package | --plan <file> | --copy-patch <src> <dst> <specfile> | --binderfs-add <dir> <name> | --bpf-batch <specfile> | --sample-read\n");return 2;
}
