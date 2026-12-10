// launcher.c — the executable of "Aquaria iPod.app" (built by install.sh).
//
// macOS only lets a background job read a removable drive (the iPod) if an app the user allowed
// is responsible for it; a bare script run by launchd is refused ("Operation not permitted").
// So launchd runs this app, and it runs aquaria-ipod-sync.sh as its child: everything the sync
// does is then on behalf of "Aquaria iPod", which macOS asks about once and remembers.
#include <errno.h>
#include <signal.h>
#include <limits.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/wait.h>

extern char **environ;

static pid_t child = 0;

// launchctl kill / logout stop the app: pass it on, so the sync's cleanup runs (it stops rsync,
// tells Aquaria, removes the server's temporary plan) instead of being left running.
// The sync runs in its own process group, so the signal reaches rsync / ssh too (bash alone
// would wait for its running rsync to finish before reacting).
static void forward(int sig) {
    if (child > 0) kill(-child, sig);
}

int main(int argc, char **argv) {
    const char *home = getenv("HOME");
    if (!home) return 64;
    char script[PATH_MAX];
    snprintf(script, sizeof script, "%s/Library/Application Support/aquaria-ipod/aquaria-ipod-sync.sh", home);

    char *args[argc + 2];
    args[0] = "/bin/bash";
    args[1] = script;
    for (int i = 1; i < argc; i++) args[i + 1] = argv[i];
    args[argc + 1] = NULL;

    pid_t pid;
    posix_spawnattr_t attr;
    posix_spawnattr_init(&attr);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETPGROUP);
    posix_spawnattr_setpgroup(&attr, 0);
    int rc = posix_spawn(&pid, "/bin/bash", NULL, &attr, args, environ);
    posix_spawnattr_destroy(&attr);
    child = pid;
    signal(SIGTERM, forward);
    signal(SIGINT, forward);
    signal(SIGHUP, forward);
    if (rc != 0) {
        fprintf(stderr, "aquaria-ipod: can't start %s (%d)\n", script, rc);
        return 127;
    }
    int status;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) return 1;
    }
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}
