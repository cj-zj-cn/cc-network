"""Send Ctrl+C to just the Windows test node, including on headless CI."""

import _thread
import sys
import threading

from mycellm.cli.main import app


def interrupt_on_eof():
    # No shared console is required. The harness closes this child's pipe.
    sys.stdin.buffer.read()
    _thread.interrupt_main()


if __name__ == "__main__":
    threading.Thread(target=interrupt_on_eof, daemon=True).start()
    app()
