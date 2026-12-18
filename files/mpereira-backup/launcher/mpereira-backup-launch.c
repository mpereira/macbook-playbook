/*
 * mpereira-backup-launch: what launchd starts. It starts one script with one verb, both fixed when it is built, passes
 * on SIGTERM, SIGINT and SIGHUP, waits for it, and exits as it exits.
 *
 * Why it exists: macOS gives Full Disk Access to an app or a binary, and checks it against the "responsible" process,
 * which is the program that launchd starts. Given to /usr/bin/python3, the access would go to every Python script.
 * Given to this small binary, it goes only to the backups. It must start the script as a child (posix_spawn) and not
 * replace itself with it (exec): after an exec, macOS would check python3 instead.
 *
 * Whoever controls what this program starts has the access, so it takes nothing from its caller: no arguments, no
 * environment, no open files, no working folder. Built with -DSYSTEM_SIDE, it runs only as root.
 *
 * The role (tasks/backup.yml) builds it:
 *   cc -O2 -Wall -Wextra -DSCRIPT='"/path/to/mpereira-backup"' -DVERB='"scheduled"' -DSYSTEM_SIDE -o ... this file
 *   codesign --force --options runtime --sign - ...
 * The hardened runtime makes macOS ignore DYLD_INSERT_LIBRARIES and keeps debuggers away. A new build has a new code
 * hash, and macOS then asks for Full Disk Access again: the role builds it only when this file or its settings change.
 */
#include <errno.h>
#include <fcntl.h>
#include <pwd.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

#ifndef SCRIPT
#error "build with -DSCRIPT='\"/path/to/mpereira-backup\"'"
#endif
#ifndef VERB
#error "build with -DVERB='\"scheduled\"'"
#endif
#define PYTHON "/usr/bin/python3"
#define NAME "mpereira-backup-launch"

static volatile pid_t child = 0;

static void pass_on(int sig) {
    if (child > 0)
        kill(child, sig);
}

static int fail(const char *what, int error) {
    fprintf(stderr, NAME ": %s: %s\n", what, strerror(error));
    return 127;
}

int main(int argc, char **argv) {
    (void)argv;
    if (argc != 1) {
        fprintf(stderr, NAME ": takes no arguments\n");
        return 64;
    }

    char home[1024 + 8];
#ifdef SYSTEM_SIDE
    if (geteuid() != 0 || getuid() != 0) {
        fprintf(stderr, NAME ": only launchd starts it, as root\n");
        return 77;
    }
    strcpy(home, "HOME=/var/root");
#else
    struct passwd *pw = getpwuid(getuid());
    if (pw == NULL || pw->pw_dir == NULL || strlen(pw->pw_dir) > 1024) {
        fprintf(stderr, NAME ": this user has no home folder\n");
        return 127;
    }
    snprintf(home, sizeof home, "HOME=%s", pw->pw_dir);
#endif
    char *env[] = {home, "PATH=/usr/bin:/bin:/usr/sbin:/sbin", "LANG=en_US.UTF-8", NULL};
    char *args[] = {PYTHON, "-I", SCRIPT, VERB, NULL};
    if (chdir("/") != 0)
        return fail("cannot go to /", errno);

    /* No signal may come between the start of the child and the line that records it. */
    sigset_t all, none;
    sigfillset(&all);
    sigemptyset(&none);
    sigprocmask(SIG_BLOCK, &all, NULL);
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = pass_on;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    posix_spawnattr_t attr;
    posix_spawn_file_actions_t files;
    int rc = posix_spawnattr_init(&attr);
    if (rc == 0)
        rc = posix_spawn_file_actions_init(&files);
    if (rc == 0)
        rc = posix_spawnattr_setflags(&attr, POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF);
    if (rc == 0)
        rc = posix_spawnattr_setsigmask(&attr, &none);
    if (rc == 0)
        rc = posix_spawnattr_setsigdefault(&attr, &all);
    if (rc == 0)
        rc = posix_spawn_file_actions_addopen(&files, 0, "/dev/null", O_RDONLY, 0);
    if (rc == 0)
        rc = posix_spawn_file_actions_addinherit_np(&files, 1);
    if (rc == 0)
        rc = posix_spawn_file_actions_addinherit_np(&files, 2);
    if (rc != 0)
        return fail("cannot prepare the child", rc);

    pid_t pid;
    rc = posix_spawn(&pid, PYTHON, &files, &attr, args, env);
    if (rc != 0)
        return fail("cannot start " PYTHON, rc);
    child = pid;
    sigprocmask(SIG_SETMASK, &none, NULL);

    int status;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR)
            return fail("waitpid", errno);
    }
    if (WIFEXITED(status))
        return WEXITSTATUS(status);
    if (WIFSIGNALED(status))
        return 128 + WTERMSIG(status);
    return 1;
}
