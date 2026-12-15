ifndef QCONFIG
QCONFIG=qconfig.mk
endif
include $(QCONFIG)

# heartbeat: QNX 8.0 pulse-timer service (see heartbeat.c)
NAME=heartbeat
SRCS=heartbeat.c
INSTALLDIR=usr/bin
CCFLAGS=-O2 -Wall -Wextra

include $(MKFILES_ROOT)/qtargets.mk
