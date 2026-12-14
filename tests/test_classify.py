#!/usr/bin/env python3
"""Unit tests for sync.classify (no data dir, no network)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sync  # noqa: E402

def check(name, got, want):
    if got != want:
        raise SystemExit(f"FAIL {name}: got {got!r} want {want!r}")
    print("ok", name)

# Exact body from 2026-12-06 X usersIdBlock refusals (ids contain 5xx-looking digits).
inactive = (
    'ConnectorError: {"detail":"One or more parameters to your request was invalid.",'
    '"errors":[{"message":"You cannot block an account that is not active.",'
    '"parameters":{"target_user_id":["2120403073285677056"]}}],'
    '"title":"Invalid Request","type":"https://api.x.com/2/problems/invalid-request"}'
)
check("not active is suspended (no status)", sync.classify(None, inactive), "suspended")
check("not active is suspended (status 400)", sync.classify(400, inactive), "suspended")
check("suspended wording", sync.classify(None, "User has been suspended"), "suspended")
check("not found", sync.classify(404, "Could not find user"), "not_found")
check("429", sync.classify(429, "Too Many Requests"), "429")
check("timeout", sync.classify(None, "timed out"), "timeout")
check("other", sync.classify(400, "something else"), "other")
print("all passed")
