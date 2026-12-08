/*
 * binderfs_add: make another binder device in a binderfs mount.
 *
 *   binderfs_add <name> [binder-control]
 *
 * The guest's framework could get a binder domain of its own (its own
 * servicemanager, so a suspended One UI framework does not hold the names it
 * needs) if binderfs gave it a second device. mkdir on binderfs is refused on
 * the phones OneOS runs on ("Operation not permitted"), so the kernel's own way
 * is used: the BINDER_CTL_ADD ioctl on the mount's binder-control node, which
 * creates <name> beside binder/hwbinder/vndbinder. The default control node is
 * /dev/binderfs/binder-control; the caller names another for an experiment.
 */
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

/* linux/android/binderfs.h: the name (BINDERFS_MAX_NAME 256) and the numbers
 * the kernel assigns. */
struct binderfs_device {
    char name[256];
    unsigned int major;
    unsigned int minor;
};

#define BINDER_CTL_ADD _IOWR('b', 1, struct binderfs_device)

int main(int argc, char **argv) {
    if (argc < 2 || argc > 3) {
        fprintf(stderr, "usage: binderfs_add <name> [binder-control]\n");
        return 2;
    }
    const char *control = argc == 3 ? argv[2] : "/dev/binderfs/binder-control";
    int fd = open(control, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        perror(control);
        return 1;
    }
    struct binderfs_device dev;
    memset(&dev, 0, sizeof(dev));
    snprintf(dev.name, sizeof(dev.name), "%s", argv[1]);
    if (ioctl(fd, BINDER_CTL_ADD, &dev) < 0) {
        perror("BINDER_CTL_ADD");
        close(fd);
        return 1;
    }
    printf("%s %u:%u\n", dev.name, dev.major, dev.minor);
    close(fd);
    return 0;
}
