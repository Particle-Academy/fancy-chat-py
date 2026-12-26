"""Plays a fixed conversation over HTTP and prints what the server answered.

Against the PHP package's end-to-end server it makes `tests/fixtures/php-wire.json`; the suite
plays the same conversation against this one and compares. See CONTRIBUTING.md.

    python scripts/record_wire.py 8765 > tests/fixtures/php-wire.json
"""

from __future__ import annotations

import http.client
import json
import re
import sys
import time
from typing import Any

Answer = tuple[int, Any]


class Player:
    def __init__(self, port: int) -> None:
        self.port = port
        self.names: dict[str, str] = {}

    def ask(self, method: str, path: str, body: Any = None, user: str = "u_1") -> Answer:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        headers = {"Content-Type": "application/json", **({"X-E2E-User": user} if user else {})}
        sent = None if method in ("GET", "DELETE") else json.dumps(body or {})
        for attempt in range(20):
            try:
                connection.connect()
                break
            except OSError:
                # A busy machine can hand out a port that is still winding down.
                if attempt == 19:
                    raise
                time.sleep(0.05)
        connection.request(method, f"/fancy-chat{path}", sent, headers)
        response = connection.getresponse()
        answer = response.status, json.loads(response.read())
        connection.close()
        return answer

    def settled(self, thread: str) -> Any:
        """The snapshot, once nothing is running."""
        for _ in range(400):
            state = self.ask("GET", f"/threads/{thread}/snapshot")[1]["snapshot"]
            if all(turn["state"] in ("settled", "awaiting-human") for turn in state["turns"]):
                return state
            time.sleep(0.02)
        raise TimeoutError(thread)

    def plain(self, value: Any) -> Any:
        """The answer with ids numbered in the order they appear, and times blanked."""

        def name(match: re.Match[str]) -> str:
            kinds = sum(1 for known in self.names if known.startswith(match[1] + "_"))
            return self.names.setdefault(match[0], f"{match[1]}_{kinds + 1}")

        words = json.dumps(value, sort_keys=True)
        words = re.sub(r"(?<![A-Za-z0-9])(m|ud|u)_[0-9a-f]{16}", name, words)
        return json.loads(re.sub(r"\d{4}-\d\d-\d\dT[0-9:.]+Z", "TIME", words))


def say(words: str, **more: Any) -> dict[str, Any]:
    return {"parts": [{"id": "p1", "kind": "text", "format": "plain", "text": words}], **more}


def play(port: int) -> list[Any]:
    p = Player(port)
    steps: list[Any] = []

    def step(method: str, path: str, body: Any = None, user: str = "u_1") -> Any:
        status, answer = p.ask(method, path, body, user)
        shown = answer
        if path.endswith("/decision") and status == 200:
            # How far the resumed turn got before the answer: that server runs it in the request.
            shown = {**answer, "seq": "SEQ"}
        steps.append(p.plain([method, path, status, shown]))
        return answer

    def look(thread: str) -> Any:
        state = p.settled(thread)
        steps.append(p.plain(["STATE", thread, state]))
        return state

    # A turn that asks, a yes that makes the change, and the change taken back.
    step("GET", "/threads/t_1/capabilities")
    step("POST", "/threads/t_1/messages", say("Go"))
    asked = look("t_1")["approvals"][0]["approvalId"]
    step("POST", f"/approvals/{asked}/decision", {"optionId": "maybe"})
    step("POST", f"/approvals/{asked}/decision", {"optionId": "yes"}, user="")
    step("POST", f"/approvals/{asked}/decision", {"optionId": "yes", "note": "fine"})
    undo = look("t_1")["undos"][0]["actionId"]
    step("POST", f"/approvals/{asked}/decision", {"optionId": "no"})
    step("POST", f"/undo/{undo}/revert")
    step("POST", f"/undo/{undo}/revert")
    step("GET", "/threads/t_1/events/poll?after=0&wait=0")
    step("GET", "/threads/t_1/events/poll?after=99&wait=0")
    step("GET", "/threads/t_1/snapshot?at=3")
    step("GET", "/threads/t_1/snapshot?at=999")
    step("POST", "/threads/t_1/cancel", {"mode": "stop"})
    turn = look("t_1")["turns"][0]["turnId"]
    step("POST", f"/threads/t_1/turns/{turn}/retry")

    # A no. Then a message that waits, one taken back, and a stop.
    step("POST", "/threads/t_2/messages", say("Go"))
    asked = look("t_2")["approvals"][0]["approvalId"]
    step("POST", f"/approvals/{asked}/decision", {"optionId": "no"})
    first = look("t_2")["messages"][0]["id"]
    step("POST", "/threads/t_2/messages", say("Again", supersedes=first))
    look("t_2")
    waiting = step("POST", "/threads/t_2/messages", say("Wait"))["messageId"]
    step("DELETE", f"/threads/t_2/queue/{waiting}", user="u_2")
    step("DELETE", f"/threads/t_2/queue/{waiting}")
    step("DELETE", f"/threads/t_2/queue/{waiting}")
    step("POST", "/threads/t_2/cancel", {"mode": "interrupt"})
    look("t_2")
    step("GET", "/threads/t_2/events/poll?after=0&wait=0")

    # A typed yes. The two servers put the same events in the log in a different order.
    step("POST", "/threads/t_3/messages", say("Go"))
    look("t_3")
    typed = step("POST", "/threads/t_3/messages", say("Approve."))
    assert typed["delivery"] == "decided"
    look("t_3")

    # A stop while a person is asked, and a decision and a new message after it.
    step("POST", "/threads/t_5/messages", say("Go"))
    asked = look("t_5")["approvals"][0]["approvalId"]
    step("POST", "/threads/t_5/cancel", {"mode": "interrupt"})
    look("t_5")
    step("POST", f"/approvals/{asked}/decision", {"optionId": "yes"})
    step("GET", "/threads/t_5/events/poll?after=0&wait=0")
    step("POST", "/threads/t_5/messages", say("Go"))
    look("t_5")

    # What is refused.
    step("POST", "/threads/t_4/messages", {})
    step("POST", "/threads/t_4/messages", {"parts": [{"id": "p", "kind": "text", "format": "html", "text": "x"}]})
    step("POST", "/threads/t_4/messages", {"parts": [{"id": "p", "kind": "question", "questionId": "q"}]})
    step("POST", "/threads/t_4/messages", say("x", supersedes="m_none"))
    step("POST", "/threads/t_4/cancel", {"mode": "later"})
    step("POST", "/threads/t_4/cancel")
    step("POST", "/threads/bad%20id/messages", say("x"))
    step("POST", "/threads/t_4/turns/u_none/retry")
    step("DELETE", "/threads/t_4/queue/m_none")
    step("POST", "/approvals/none/decision", {"optionId": "yes"})
    step("POST", "/questions/none/answer")
    step("POST", "/undo/none/revert")
    step("GET", "/threads/t_4/snapshot")
    return steps


if __name__ == "__main__":
    print(json.dumps(play(int(sys.argv[1])), indent=1, sort_keys=True))
