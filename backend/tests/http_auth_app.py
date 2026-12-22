"""Test-only HTTP application with the frozen compatibility clock.

Portal delegation settings arrive through the environment of the owning verifier;
this entrypoint never selects a historical owner adapter.
"""

import os
import sys
import time

from scope_guard_api.main import create_app

from scope_guard.core.config import Settings

app = create_app(
    Settings(_env_file=None),
    clock=time.time if os.environ.get("SCG_AUTH_REALTIME") == "1" else lambda: 1791622800,
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(sys.argv[1]),
        loop="scope_guard.database.session:event_loop",
    )
