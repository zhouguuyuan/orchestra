#!/usr/bin/env bash
# The legacy gateway release protocol is retired; the historical implementation is kept only in docs/archive/legacy-stage.sh.txt.
printf '%s\n' 'The legacy staging release entry point is retired; use orchestra publish to validate, back up and publish the selected standalone instance.' >&2
exit 2
