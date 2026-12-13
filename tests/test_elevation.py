"""The gate: single-use nonces bound to the tool, the arguments and the user, and the audit log."""
import sqlite3

from mcp_decision_server import elevation


class Clock:
    """A clock the test advances."""

    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        """Move the clock on."""
        self.t += seconds


def test_arg_hash_is_canonical():
    """The hash does not see the arguments' order, and does see a changed value."""
    assert elevation.arg_hash({"a": 1, "b": 2}) == elevation.arg_hash({"b": 2, "a": 1})
    assert elevation.arg_hash({"a": 1}) != elevation.arg_hash({"a": 2})


def test_a_nonce_round_trips():
    """A nonce verifies against the call it was issued for, and says what the answer must carry."""
    gate = elevation.Gate()
    issued = gate.issue("query_x", "h", "u1", "read:hr", "restricted")
    assert set(issued) == {"nonce", "expires"}
    assert gate.verify(issued["nonce"], "query_x", "h", "u1") == \
        {"scope": "read:hr", "classification": "restricted"}


def test_a_nonce_refuses_the_wrong_tool_arguments_or_user():
    """A nonce is bound to the call: each of the three, wrong in one place, is refused."""
    gate = elevation.Gate()
    wrong_tool = gate.issue("query_x", "h", "u1", "read:hr", "restricted")["nonce"]
    wrong_arguments = gate.issue("query_x", "h", "u1", "read:hr", "restricted")["nonce"]
    wrong_user = gate.issue("query_x", "h", "u1", "read:hr", "restricted")["nonce"]
    assert gate.verify(wrong_tool, "query_y", "h", "u1") is None
    assert gate.verify(wrong_arguments, "query_x", "other", "u1") is None
    assert gate.verify(wrong_user, "query_x", "h", "u2") is None


def test_any_presentation_consumes_the_nonce():
    """A refused presentation spends the nonce, so it cannot be tried again with a better fit."""
    gate = elevation.Gate()
    nonce = gate.issue("query_x", "h", "u1", "read:hr", "restricted")["nonce"]
    assert gate.verify(nonce, "query_x", "h", "u2") is None
    assert gate.verify(nonce, "query_x", "h", "u1") is None


def test_an_expired_nonce_is_refused():
    """A nonce is valid only until its expiry, checked against the clock at the verify."""
    clock = Clock()
    gate = elevation.Gate(ttl=60, now=clock)
    nonce = gate.issue("query_x", "h", "u1", "read:hr", "restricted")["nonce"]
    clock.advance(61)
    assert gate.verify(nonce, "query_x", "h", "u1") is None


def test_an_expired_nonce_is_swept():
    """Issuing drops the nonces that have expired, so the gate does not grow without bound."""
    clock = Clock()
    gate = elevation.Gate(ttl=60, now=clock)
    stale = gate.issue("query_x", "h", "u1", "read:hr", "restricted")["nonce"]
    clock.advance(61)
    fresh = gate.issue("query_x", "h", "u1", "read:hr", "restricted")["nonce"]
    # pylint: disable-next=protected-access
    assert stale not in gate._issued and fresh in gate._issued


def test_a_token_older_than_the_nonce_is_refused():
    """The token must have been asked for after the read was, within the leeway for the issuer's clock."""
    clock = Clock()
    gate = elevation.Gate(now=clock)
    stale = gate.issue("query_x", "h", "u1", "read:hr", "restricted")["nonce"]
    assert gate.verify(stale, "query_x", "h", "u1", token_iat=clock() - 40) is None
    fresh = gate.issue("query_x", "h", "u1", "read:hr", "restricted")["nonce"]
    assert gate.verify(fresh, "query_x", "h", "u1", token_iat=clock() - 20) is not None
    unchecked = gate.issue("query_x", "h", "u1", "read:hr", "restricted")["nonce"]
    assert gate.verify(unchecked, "query_x", "h", "u1") is not None


def test_the_audit_row_holds_every_field(tmp_path):
    """Every field the log takes is in the row, and a None nonce, version, iat or acknowledgment is kept."""
    path = tmp_path / "audit.sqlite3"
    log = elevation.AuditLog(path)
    log.record(user="u1", client_id="c1", tool="query_x", arg_hash="h", record="n1", version="v1",
               classification="restricted", scope="read:hr", nonce=None, token_iat=1.5,
               acknowledged_at=2.5, outcome="read")
    log.record(user="u1", client_id="c1", tool="query_x", arg_hash="h", record="n1", version=None,
               classification="restricted", scope="read:hr", nonce="k1", token_iat=None,
               acknowledged_at=None, outcome="refused")
    rows = sqlite3.connect(path).execute("SELECT * FROM reads ORDER BY rowid").fetchall()
    assert rows == [
        ("u1", "c1", "query_x", "h", "n1", "v1", "restricted", "read:hr", None, 1.5, 2.5, "read"),
        ("u1", "c1", "query_x", "h", "n1", None, "restricted", "read:hr", "k1", None, None, "refused"),
    ]


def test_name_record_is_taken_once():
    """The record the owner's code names is written once, then the name is cleared."""
    elevation.name_record("n1")
    assert elevation.take_record() == "n1"
    assert elevation.take_record() is None
