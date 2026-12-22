"""The AI: what it is asked, what is kept of its answers, and what happens when it fails."""

import json
from typing import Any

import anthropic
import httpx2
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from tests.lab_market import CROSS, FROM_THE_FUTURE
from trading.backtest.models import SavedStrategy
from trading.lab import guide
from trading.lab.ai import AiBusy, AiFailed, Answer, Claude, Model, connect, save_key
from trading.lab.examples import EXAMPLES
from trading.lab.models import AiSettings, LabMessage, LabStrategy, LabVersion
from trading.lab.trial import try_out
from trading.lab.writer import Writer
from trading.sandbox.client import Sandbox

STRADDLE = {
    "underlying": "NIFTY", "enter_at": "09:20", "exit_at": "15:15",
    "legs": [
        {"side": "sell", "option": "CE", "stop_pct": 30},
        {"side": "sell", "option": "PE", "stop_pct": 30},
    ],
}  # fmt: skip


def says(kind: str, **more: Any) -> dict[str, Any]:
    lists: dict[str, Any] = {key: [] for key in ("assumptions", "unsupported", "questions")}
    return {
        "kind": kind, "name": "EMA cross", "reply": "Here it is.", "rules": ["Buys on a cross"],
        "code": "", "options": "", **lists, **more,
    }  # fmt: skip


class Scripted:
    """Gives prepared answers and remembers what it was asked."""

    def __init__(self, *answers: dict[str, Any] | Exception) -> None:
        self.answers, self.asked = list(answers), []  # type: ignore[var-annotated]

    def ask(self, system: str, turns: list[Any], schema: dict[str, Any]) -> Answer:
        self.asked.append(turns)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Answer(answer, json.dumps(answer), 1000, 200)


def request(db: Session, text: str = "Buy when the fast EMA crosses", **more: Any) -> LabMessage:
    strategy = db.scalars(select(LabStrategy)).first() or LabStrategy(name="Buy", created_by="me")
    db.add(strategy)
    db.flush()
    row = LabMessage(strategy_id=strategy.id, role="user", text=text, state="waiting", **more)
    db.add(row)
    db.commit()
    return row


def answered(engine: Engine, db: Session, path: str, claude: Scripted) -> LabMessage:
    writer = Writer(engine, lambda _: claude, lambda: Sandbox(path))
    assert writer.step()
    db.expire_all()
    return db.scalars(select(LabMessage).order_by(LabMessage.id.desc())).first()  # type: ignore[return-value]


def test_code_that_works_becomes_a_version(engine: Engine, db: Session, socket_path: str) -> None:
    asked = request(db, source="//@version=6\nstrategy('x')")
    claude = Scripted(says("code", code=CROSS))
    answer = answered(engine, db, socket_path, claude)
    version = db.scalars(select(LabVersion)).one()
    assert (answer.role, answer.version_id, answer.text) == ("ai", version.id, "Here it is.")
    assert [item["name"] for item in version.inputs] == ["fast", "slow"]
    assert version.notes["rules"] == ["Buys on a cross"]
    assert db.get_one(LabMessage, asked.id).state == "done"
    assert db.scalars(select(LabStrategy.name)).one() == "EMA cross"
    [[turn]] = claude.asked
    assert "<script>\n//@version=6" in turn["content"]
    assert "Buy when the fast EMA crosses" in turn["content"]
    # The next request brings the code and what was said before.
    request(db, "Make it slower")
    claude = Scripted(says("talk", reply="It is slow already."))
    answered(engine, db, socket_path, claude)
    said = claude.asked[0][0]["content"]
    assert "<current_code version='1'>" in said
    assert "You: Here it is." in said
    assert len(db.scalars(select(LabVersion)).all()) == 1


def test_mistakes_are_corrected_before_the_user_sees_them(
    engine: Engine, db: Session, socket_path: str
) -> None:
    request(db)
    broken = CROSS.replace("ta.ema(bars.close, p.slow)", "ta.emma(bars.close, p.slow)")
    claude = Scripted(
        says("code", code=broken), says("code", code=FROM_THE_FUTURE), says("code", code=CROSS)
    )
    answer = answered(engine, db, socket_path, claude)
    assert answer.version_id is not None
    assert (answer.tokens_in, answer.tokens_out) == (3000, 600)
    second, third = claude.asked[1][-1]["content"], claude.asked[2][-1]["content"]
    assert "Line 8: AttributeError" in second
    assert "prices from the future" in third
    assert len(db.scalars(select(LabVersion)).all()) == 1


def test_it_gives_up(engine: Engine, db: Session, socket_path: str) -> None:
    request(db)
    claude = Scripted(*[says("code", code="inputs = {}")] * 5)
    failed = answered(engine, db, socket_path, claude)
    assert failed.state == "failed"
    assert "It needs a function strategy(bars, p)" in (failed.error or "")
    assert db.scalars(select(LabVersion)).all() == []


def test_an_option_strategy_goes_to_its_own_tester(
    engine: Engine, db: Session, socket_path: str
) -> None:
    request(db, "Sell the Nifty straddle at 9:20 with 30% stops")
    wrong = json.dumps(STRADDLE | {"exit_at": "16:00"})
    claude = Scripted(says("options", options=wrong), says("options", options=json.dumps(STRADDLE)))
    answer = answered(engine, db, socket_path, claude)
    assert "between 09:16 and 15:29" in claude.asked[1][-1]["content"]
    saved = db.get_one(SavedStrategy, answer.option_strategy_id)
    assert saved.definition["legs"][0]["stop_pct"] == 30


def test_trouble_with_the_service(
    engine: Engine, db: Session, socket_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("threading.Event.wait", lambda *_: True)
    request(db)
    busy = AiBusy("The AI service has a problem right now")
    claude = Scripted(busy, busy, busy)
    assert answered(engine, db, socket_path, claude).state == "waiting"
    answered(engine, db, socket_path, claude)
    failed = answered(engine, db, socket_path, claude)
    assert failed.state == "failed"
    request(db)
    writer = Writer(engine, lambda _: None, lambda: Sandbox(socket_path))
    writer.step()
    db.expire_all()
    last = db.scalars(select(LabMessage).order_by(LabMessage.id.desc())).first()
    assert last is not None
    assert last.error == "Add an AI key under AI settings first"


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda item: item.key)
def test_the_examples_work(socket_path: str, example: Any) -> None:
    with Sandbox(socket_path) as box:
        tried = try_out(box, example.code)
    assert tried.problem is None
    assert tried.trades > 20


def test_the_example_in_the_instructions_works(socket_path: str) -> None:
    code = guide.instructions().split("```python\n")[1].split("```")[0]
    with Sandbox(socket_path) as box:
        tried = try_out(box, code)
    assert (tried.problem, tried.trades > 20) == (None, True)


# The connection


def stream(text: str, stop: str = "end_turn") -> httpx2.Response:
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "m", "content": [],
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 90},
        }},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
         "usage": {"output_tokens": 7}},
        {"type": "message_stop"},
    ]  # fmt: skip
    body = "".join(f"event: {item['type']}\ndata: {json.dumps(item)}\n\n" for item in events)
    return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"})


def claude_that(answer: Any) -> tuple[Claude, list[Any]]:
    seen: list[Any] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        seen.append((request, json.loads(request.content) if request.content else None))
        reply = answer(len(seen)) if callable(answer) else answer
        assert isinstance(reply, httpx2.Response)
        return reply

    client = anthropic.Anthropic(
        api_key="k",
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handle)),
    )
    return Claude("k", "some-model", client), seen


def error(status: int, kind: str, message: str) -> httpx2.Response:
    body = {"type": "error", "error": {"type": kind, "message": message}}
    return httpx2.Response(status, json=body)


def test_what_is_sent_to_the_service() -> None:
    claude, seen = claude_that(stream('{"kind": "talk"}'))
    answer = claude.ask("Rules", [{"role": "user", "content": "Hello"}], guide.ANSWER)
    assert answer.data == {"kind": "talk"}
    assert (answer.tokens_in, answer.tokens_out) == (100, 7)
    [(sent, body)] = seen
    assert sent.url.path == "/v1/messages"
    assert body["model"] == "some-model"
    assert body["output_config"]["format"]["schema"] == guide.ANSWER
    assert body["system"][0]["cache_control"]["ttl"] == "1h"
    assert body["fallbacks"] == "default"
    assert "server-side-fallback" in sent.headers["anthropic-beta"]


def test_a_model_without_a_fallback() -> None:
    def answer(count: int) -> httpx2.Response:
        if count == 1:
            return error(400, "invalid_request_error", "fallbacks is not supported")
        return stream("{}")

    claude, seen = claude_that(answer)
    assert claude.ask("Rules", [{"role": "user", "content": "Hi"}], guide.ANSWER).data == {}
    assert "fallbacks" not in seen[1][1]


@pytest.mark.parametrize(
    ("reply", "kind", "words"),
    [
        (error(401, "authentication_error", "invalid"), AiFailed, "key was not accepted"),
        (error(404, "not_found_error", "no model"), AiFailed, "not available any more"),
        (error(429, "rate_limit_error", "slow down"), AiBusy, "limiting requests"),
        (error(529, "overloaded_error", "busy"), AiBusy, "has a problem"),
        (error(400, "invalid_request_error", "Your credit balance is too low"), AiFailed,
         "credit balance"),
        (stream("", "refusal"), AiFailed, "declined"),
        (stream("{", "max_tokens"), AiFailed, "too long"),
        (stream("{", "schema_enforcement_failed"), AiBusy, "could not be used"),
    ],
)  # fmt: skip
def test_errors_are_explained(reply: httpx2.Response, kind: type[Exception], words: str) -> None:
    claude, _ = claude_that(reply)
    with pytest.raises(kind, match=words):
        claude.ask("Rules", [{"role": "user", "content": "Hi"}], guide.ANSWER)


def test_the_key_is_kept_secret(db: Session) -> None:
    save_key(db, "sk-very-secret", Model("m", "Model"), "me")
    db.commit()
    assert b"secret" not in db.get_one(AiSettings, 1).key_encrypted
    assert connect(db) is not None
