/*
 * heartbeat.c - a tiny QNX 8.0 service used by the BootGraph codelab.
 *
 * It demonstrates the idiomatic QNX pattern for periodic work without a
 * polling loop: create a channel, attach a connection to it, arm a POSIX
 * timer that delivers a *pulse* (a small, non-blocking QNX IPC message)
 * every second, and block in MsgReceivePulse().  The microkernel wakes the
 * thread exactly when the pulse arrives - no busy-waiting, no sleep drift.
 *
 * Build (QNX SDP 8.0):  make            (recursive make, see common.mk)
 *                        qcc -Vgcc_ntox86_64 -o heartbeat heartbeat.c
 */
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <sys/neutrino.h>
#include <sys/siginfo.h>

#define PULSE_CODE_HEARTBEAT (_PULSE_CODE_MINAVAIL + 1)

int main(void)
{
    int chid = ChannelCreate(0);
    if (chid == -1) {
        perror("ChannelCreate");
        return EXIT_FAILURE;
    }

    int coid = ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    if (coid == -1) {
        perror("ConnectAttach");
        return EXIT_FAILURE;
    }

    struct sigevent event;
    SIGEV_PULSE_INIT(&event, coid, SIGEV_PULSE_PRIO_INHERIT,
                     PULSE_CODE_HEARTBEAT, 0);

    timer_t timer;
    if (TimerCreate(CLOCK_REALTIME, &event, &timer) == -1) {
        perror("TimerCreate");
        return EXIT_FAILURE;
    }

    struct itimerspec its;
    its.it_value.tv_sec = 1;
    its.it_value.tv_nsec = 0;
    its.it_interval.tv_sec = 1;
    its.it_interval.tv_nsec = 0;
    if (timer_settime(timer, 0, &its, NULL) == -1) {
        perror("timer_settime");
        return EXIT_FAILURE;
    }

    printf("heartbeat: running, one pulse per second\n");
    fflush(stdout);

    unsigned long beats = 0;
    for (;;) {
        struct _pulse pulse;
        int rcvid = MsgReceivePulse(chid, &pulse, sizeof(pulse), NULL);
        if (rcvid == -1) {
            if (errno == EINTR) {
                continue;
            }
            perror("MsgReceivePulse");
            return EXIT_FAILURE;
        }
        if (pulse.code == PULSE_CODE_HEARTBEAT) {
            printf("heartbeat: beat %lu\n", ++beats);
            fflush(stdout);
        }
    }
}
