/* SPDX-License-Identifier: GPL-3.0-or-later */
/*
 * Read-only XFS user quota probe. The trusted controller opens a protected
 * filesystem descriptor, drops to the inspected identity, then invokes us.
 * No mount paths, UID overrides, quota setters or privileged helper.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <linux/dqblk_xfs.h>
#include <linux/magic.h>
#include <linux/quota.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/vfs.h>
#include <unistd.h>

#ifndef SYS_quotactl_fd
#error Linux headers with quotactl_fd are required
#endif

static int refuse(void)
{
    fputs("F02 kernel quota probe refused.\n", stderr);
    return 1;
}

int main(int argc, char **argv)
{
    struct stat st;
    struct statfs fs;
    struct fs_quota_statv state = {0};
    struct if_dqblk quota = {0};
    char *end = NULL;
    long number;
    uid_t uid = geteuid();
    const unsigned int flags = FS_QUOTA_UDQ_ACCT | FS_QUOTA_UDQ_ENFD;
    const unsigned int valid = QIF_LIMITS | QIF_USAGE;

    if (argc != 2 || uid == 0 || getuid() != uid ||
        argv[1][0] < '0' || argv[1][0] > '9')
        return refuse();
    errno = 0;
    number = strtol(argv[1], &end, 10);
    if (errno || *end != '\0' || number < 3 || number > INT_MAX)
        return refuse();

    int fd = (int)number;
    if (fstat(fd, &st) || !S_ISDIR(st.st_mode) ||
        fstatfs(fd, &fs) || fs.f_type != XFS_SUPER_MAGIC)
        return refuse();

    state.qs_version = FS_QSTATV_VERSION1;
    if (syscall(SYS_quotactl_fd, fd,
                ((unsigned int)Q_XGETQSTATV << SUBCMDSHIFT) | USRQUOTA,
                0U, &state) ||
        (state.qs_flags & flags) != flags)
        return refuse();

    if (syscall(SYS_quotactl_fd, fd,
                ((unsigned int)Q_GETQUOTA << SUBCMDSHIFT) | USRQUOTA,
                uid, &quota) ||
        (quota.dqb_valid & valid) != valid ||
        quota.dqb_bhardlimit == 0 || quota.dqb_ihardlimit == 0 ||
        quota.dqb_bhardlimit > UINT64_MAX / QIF_DQBLKSIZE)
        return refuse();

    printf("{\"hard_bytes\":%" PRIu64 ",\"used_bytes\":%" PRIu64
           ",\"hard_inodes\":%" PRIu64 ",\"used_inodes\":%" PRIu64 "}\n",
           (uint64_t)quota.dqb_bhardlimit * QIF_DQBLKSIZE,
           (uint64_t)quota.dqb_curspace,
           (uint64_t)quota.dqb_ihardlimit,
           (uint64_t)quota.dqb_curinodes);
    return ferror(stdout) ? 1 : 0;
}
