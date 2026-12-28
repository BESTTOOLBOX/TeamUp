"""One writer at a time on the shared stall log.

The children append their dumps to ``TEAMUP_TEST_STALL_DUMP_LOG`` and the
parent appends the ``=== <test>`` header before it asks for them. Both go
through :func:`append`. Windows seeks to the end and then writes, which is why
this is a byte-range lock on a side file rather than append mode alone: writers
that hold the lock cannot land inside each other's block. A writer that cannot
take the lock within ``LOG_TURN_SECONDS``, or cannot open the lock file at all,
still appends its block, under a ``--- unlocked:`` line that says the block was
written without the lock, and says so on stderr.

An unlocked write normally happens exactly while another process holds the
lock. Because Windows seeks to the end and then writes, it can land inside that
writer's block or overwrite part of it, and that block carries no mark. The
trade-off is accepted (#640): a reader gets the entry, and an unlocked, missing
or damaged one is not evidence that a process failed to answer.
"""

import sys
import time
from contextlib import contextmanager

# Well below the 5 seconds a test waits for the dump.
LOG_TURN_SECONDS = 2
# Not the parent's "=== " shape: a marker must not read as a test header.
UNLOCKED_HEADER = "--- unlocked: written without the lock, may interleave"


@contextmanager
def turn(kept):
    """Let one process append at a time: Windows seeks to the end, then writes."""
    if sys.platform != "win32":
        yield
        return

    import msvcrt

    with open(f"{kept}.lock", "a+b") as lock:
        # LK_LOCK would retry only once a second. Windows releases it if this process is killed.
        deadline = time.monotonic() + LOG_TURN_SECONDS
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def _say(note):
    print(note, file=sys.stderr, flush=True)


def append(kept, text):
    """Append one block to the shared log, marked when it had no lock."""
    taken = False
    try:
        with turn(kept):
            taken = True
            with open(kept, "a", encoding="utf-8") as log:
                log.write(text)
        return
    except OSError as error:
        reason = type(error).__name__
        if taken:
            # The lock was taken; the log, or the release of the lock, failed.
            _say(f"stall-watch: shared log skipped ({reason})")
            return
        block = f"{UNLOCKED_HEADER} ({reason})\n{text}"
    try:
        with open(kept, "a", encoding="utf-8") as log:
            log.write(block)
    except OSError as error:
        _say(f"stall-watch: shared log skipped ({type(error).__name__})")
    else:
        _say(f"stall-watch: shared log written unlocked ({reason})")
