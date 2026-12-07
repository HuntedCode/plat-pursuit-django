import time
import signal
import sys
import threading
from django.core.management.base import BaseCommand
from trophies.token_keeper import TokenKeeper

class Command(BaseCommand):
    help = 'Starts the TokenKeeper singleton process for managing PSN API tokens and job queues.'

    def handle(self, *args, **options):
        token_keeper = TokenKeeper()
        if token_keeper is None:
            self.stdout.write("TokenKeeper already running in another process")
            return
        self.stdout.write("TokenKeeper started - 3 instances live!")

        stopping = threading.Lock()

        def signal_handler(sig, frame):
            # Drain first: job threads are daemons, so exiting at once cut every in-flight job off mid-way
            # (a concept merge among them). drain() stops intake, waits up to its deadline, and re-queues
            # whatever is still running. A second signal is ignored: handling it would interrupt the first
            # handler on this same thread, while it may hold a lock the second needs, or exit before the
            # overruns are re-queued. The platform's SIGKILL is the hard stop. A non-blocking acquire checks
            # and sets in one call, so a second signal cannot slip in between the two.
            if not stopping.acquire(blocking=False):
                return
            self.stdout.write(f"Signal received, draining TokenKeeper (up to {token_keeper.drain_seconds}s)...")
            token_keeper.drain()
            token_keeper._cleanup()
            self.stdout.write("TokenKeeper stopped and Redis state cleaned")
            sys.exit(0)


        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)

        try:
            while True:
                time.sleep(60)
                stats = token_keeper.stats
                # Brief heartbeat: count of healthy / busy instances. Full
                # per-instance detail is published to Redis at the same cadence
                # for the staff dashboard (token_keeper_stats:* channel).
                healthy = sum(1 for s in stats.values() if s.get('healthy'))
                busy = sum(1 for s in stats.values() if s.get('busy'))
                self.stdout.write(
                    f"TokenKeeper heartbeat instances={len(stats)} "
                    f"healthy={healthy} busy={busy}"
                )
        except Exception as e:
            self.stderr.write(f"Unexpected error: {e}")
            token_keeper._cleanup()
            raise