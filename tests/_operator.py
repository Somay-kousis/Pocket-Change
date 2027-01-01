"""The test operator credential.

/mandates, /agents and /approvals now need X-Operator-Token. The suite plays the
operator, so every test client carries it; conftest sets the matching value in
the environment. Attack tests build their own clients without it.
"""

OPERATOR_TOKEN = "test-operator-credential"
OPERATOR_HEADERS = {"X-Operator-Token": OPERATOR_TOKEN}


def approve(client, approval_id, *, digest=None, **extra):
    """Say yes the way a person does: to what the queue showed.

    Uses the digest of the waiting item unless a test supplies another.
    """
    if digest is None:
        waiting = client.get("/approvals", headers=OPERATOR_HEADERS).json()["pending"]
        digest = next((p["digest"] for p in waiting if p["approval_id"] == approval_id), "0" * 64)
    return client.post(f"/approvals/{approval_id}",
                       json={"decision": "approve", "digest": digest, **extra})
