"""Model-made choices within safe bounds (choices.py, owner decisions
2026-12-18 "Decides within safe bounds" and Revision 3, owner overrides)."""

import asyncio
import json
import re
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from . import choices
from . import constants as c
from .client import AtrinikClient, ClientConfig
from .model import Item
from .tasks import FarmTask, JunkPolicy, SafetyPolicy, TaskEngine


def choice_answer(pick, reason="best for her task", *, raw=None):
    """A chat-completions reply whose message picks ``pick``."""
    content = raw if raw is not None else json.dumps({"pick": pick, "reason": reason})
    return json.dumps({"choices": [{"message": {"role": "assistant",
                                                "content": content}}]}).encode()


def gear_client():
    """Worn sandals, two clear boot upgrades and cursed boots."""
    class FakeClient:
        def __init__(self):
            current = Item(1, flags=c.ITEM_APPLIED, item_type=c.TYPE_BOOTS,
                           quality=10, condition=50, name="worn sandals")
            best = Item(2, item_type=c.TYPE_BOOTS, quality=90, condition=100,
                        name="fine boots")
            good = Item(3, item_type=c.TYPE_BOOTS, quality=80, condition=100,
                        name="sturdy boots")
            cursed = Item(4, flags=c.ITEM_CURSED, item_type=c.TYPE_BOOTS, quality=99,
                          condition=100, name="black boots")
            self.state = types.SimpleNamespace(
                stats={"level": 10}, inventory=[current, best, good, cursed],
                items={1: current, 2: best, 3: good, 4: cursed},
                equipment={c.EQUIP_BOOTS: 1})
            self.applied = []

        async def apply(self, tag):
            self.applied.append(tag)

        async def lock_item(self, tag):
            return None
    return FakeClient()


def rated(xp, safety, **extra):
    """A build's encounter rating as the analyzer stamps it."""
    from .farm_analyzer import ENCOUNTER_SCHEMA
    return {"xp_hour": xp, "encounter_safety": safety, "worst_pack": 1,
            "analyzer_schema_version": ENCOUNTER_SCHEMA, "encounter_applied": True,
            **extra}


class ChoiceTestCase(unittest.TestCase):
    KEY = "sk-test-not-a-real-choice-key"

    def setUp(self):
        self.now = 1000.0
        self.calls = []
        self.replies = []

    def clock(self):
        return self.now

    def transport(self, url, headers, body, timeout):
        self.calls.append((url, dict(headers), json.loads(body), timeout))
        reply = self.replies.pop(0) if self.replies else (200, choice_answer("a"))
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def broker(self, **kwargs):
        kwargs.setdefault("key", self.KEY)
        return choices.ChoiceBroker("http://127.0.0.1:9/", transport=self.transport,
                                    clock=self.clock, **kwargs)

    @staticmethod
    def request(kind="gear", key="slot", ids=("a", "b", "c"), rules="a", bounds=None,
                goals=()):
        bounds = bounds or {}
        return choices.ChoiceRequest(
            kind, key, tuple(choices.Option(i, f"item {i}", {"score": 10 - n},
                                            bounds.get(i, ""))
                             for n, i in enumerate(ids)),
            rules, {"level": 20, "build": "melee"}, tuple(goals))


class ChoiceBrokerTests(ChoiceTestCase):
    def test_off_by_default_starts_nothing_and_sends_nothing(self):
        from .cli import parser as cli_parser, start_choices
        args = cli_parser().parse_args(["web"])
        self.assertEqual((args.choices_url, args.choices_enabled, args.choices_model,
                          args.choices_key_file, args.choices_kinds),
                         ("", False, "medium", None, "all"))
        client = AtrinikClient(ClientConfig(character="Sera"))
        self.assertFalse(client.choices.active)
        with patch("urllib.request.OpenerDirector.open",
                   side_effect=AssertionError("sent")) as opened:
            start_choices(client, args)
            decision = client.choices.decide(self.request(), wait=10.0)
        self.assertFalse(client.choices.active)
        self.assertFalse(opened.called)
        self.assertNotIn("sera-choices", {t.name for t in threading.enumerate()})
        # Off: her rules' pick at once, never a wait, nothing recorded.
        self.assertEqual((decision.pick, decision.source, decision.cause), ("a", "rules", "off"))
        status = client.choices.status()
        self.assertEqual((status["active"], status["model"], status["recent"]), (False, "", []))
        # The gear loop is unchanged: her best upgrade, at once, with no
        # question.
        gear = gear_client()
        gear.choices = client.choices
        self.assertTrue(asyncio.run(FarmTask().maintain_inventory(gear)))
        self.assertEqual(gear.applied, [2])
        self.assertEqual(client.choices.status()["queue"], 0)

    def test_choices_enabled_reuses_the_interpreter_endpoint_and_kind_switches(self):
        from .cli import choices_endpoint, parser as cli_parser
        key = Path(tempfile.mkdtemp()) / "key"
        args = cli_parser().parse_args(["--interpreter-url", "http://127.0.0.1:9",
                                        "--interpreter-key-file", str(key), "web"])
        self.assertEqual(choices_endpoint(args), ("", None))
        args.choices_enabled = True
        self.assertEqual(choices_endpoint(args), ("http://127.0.0.1:9", key))
        args.choices_url = "http://10.0.0.5:8"
        self.assertEqual(choices_endpoint(args), ("http://10.0.0.5:8", None))
        self.assertEqual(choices.parse_kinds("farm, gear"), ("gear", "farm"))
        self.assertEqual(choices.parse_kinds("all"), choices.KINDS)
        with self.assertRaises(ValueError):
            choices.parse_kinds("gear,trade")
        # A kind switched off keeps her rules' pick, and is counted so.
        broker = self.broker(kinds=("farm",))
        for _ in range(3):
            decision = broker.decide(self.request("gear"))
        self.assertEqual((decision.pick, decision.cause), ("a", "kind-off"))
        self.assertEqual(self.calls, [])
        # Counted once a decision, never recorded or stored.
        status = broker.status()
        self.assertEqual((status["causes"]["gear"], status["counts"]["gear"], status["recent"]),
                         ({"kind-off": 1}, {}, []))

    def test_the_model_sees_only_the_allowed_set_and_must_pick_from_it(self):
        broker = self.broker()
        request = self.request(bounds={"c": "cursed"}, goals=("level wizardry",))
        # Asked, not waited for: her rules' pick now ("pending").
        first = broker.decide(request)
        self.assertEqual((first.pick, first.cause), ("a", "pending"))
        self.replies.append((200, choice_answer("c")))      # outside the set
        broker.step()
        (_, headers, body, _), = self.calls
        self.assertEqual(headers["Authorization"], f"Bearer {self.KEY}")
        shown = json.loads(body["messages"][1]["content"])
        self.assertEqual([o["id"] for o in shown["options"]], ["a", "b"])
        self.assertEqual(shown["owner_goals"], ["level wizardry"])
        self.assertEqual(shown["rules_pick"], "a")
        self.assertEqual(body["response_format"]["json_schema"]["schema"]["properties"]
                         ["pick"]["enum"], ["a", "b"])
        # No "think" field (local_model: through the gateway "think": false
        # only moves the reasoning into the content), and room for it.
        self.assertNotIn("think", body)
        self.assertGreaterEqual(body["max_tokens"], 1500)
        ignored = broker.decide(request)
        self.assertEqual((ignored.pick, ignored.source, ignored.cause), ("a", "rules",
                                                                        "out-of-set"))
        # An unknown id, and an answer that is not the schema's JSON.
        for raw, cause in ((json.dumps({"pick": "zz", "reason": ""}), "out-of-set"),
                           ("I would take b", "invalid")):
            other = self.request(key=f"slot-{cause}")
            broker.decide(other)
            self.replies.append((200, choice_answer(None, raw=raw)))
            broker.step()
            self.assertEqual(broker.decide(other).cause, cause)
        # A valid pick is taken, its reason kept and cleaned.
        picked = self.request(key="slot-ok")
        broker.decide(picked)
        self.replies.append((200, choice_answer("b", "[b]sharper[/b] edge")))
        broker.step()
        decision = broker.decide(picked)
        self.assertEqual((decision.pick, decision.source, decision.reason, decision.overridden),
                         ("b", "model", "sharper edge", False))

    def test_timeout_falls_back_and_a_late_answer_applies_next_time(self):
        broker = self.broker()
        request = self.request()
        self.assertIsNone(broker.decide(request, wait=10.0))
        self.now += 5
        self.assertIsNone(broker.decide(request, wait=10.0))
        self.now += 6
        late = broker.decide(request, wait=10.0)
        self.assertEqual((late.pick, late.cause), ("a", "timeout"))
        self.replies.append((200, choice_answer("b")))
        broker.step()
        self.assertEqual(broker.decide(request, wait=10.0).pick, "b")
        # A request that times out on the wire backs the endpoint off.
        other = self.request(key="other")
        broker.decide(other)
        self.replies.append(TimeoutError())
        broker.step()
        self.assertEqual(broker.decide(other).cause, "endpoint-down")
        self.assertEqual(broker.last_error, "timeout")
        self.assertIsNotNone(broker.backoff_until)

    def test_a_wait_never_restarts_when_the_question_is_asked_again(self):
        broker = self.broker(queue_limit=1)
        request = self.request()
        self.assertIsNone(broker.decide(request, wait=10.0))
        broker.decide(self.request(key="other"))           # drops the first
        self.now += 6
        # Asked again (it was dropped), still within the first wait.
        self.assertIsNone(broker.decide(request, wait=10.0))
        self.now += 5
        late = broker.decide(request, wait=10.0)
        self.assertEqual((late.pick, late.cause), ("a", "timeout"))
        # Refused and asked again: the same.
        broker = self.broker()
        refused = self.request(key="refused")
        self.assertIsNone(broker.decide(refused, wait=10.0))
        self.replies.append((400, b""))
        broker.step()
        self.now = broker.backoff_until + 1                # 15 s later
        self.assertEqual(broker.decide(refused, wait=10.0).cause, "timeout")

    def test_settled_outcomes_never_evict_a_queued_question(self):
        broker = self.broker(kinds=("farm",))
        queued = self.request(kind="farm")
        broker.decide(queued)
        for index in range(choices.ENTRY_LIMIT + 50):
            broker.decide(self.request(kind="gear", key=f"k{index}"))
        self.assertEqual(broker.status()["queue"], 1)
        self.replies.append((200, choice_answer("b")))
        broker.step()
        self.assertEqual(broker.decide(queued).pick, "b")

    def test_a_memory_that_cannot_be_written_never_stops_the_answers(self):
        import sqlite3

        class Broken:
            def record_choice(self, character, record):
                raise sqlite3.OperationalError("disk I/O error")
        broker = self.broker(store=lambda: Broken(), character=lambda: "Sera")
        first = self.request(key="one")
        broker.decide(first)        # a record waits to be written
        broker.decide(self.request(key="two"))
        self.replies += [(200, choice_answer("b")), (200, choice_answer("c"))]
        broker.step()
        broker.step()
        self.assertEqual(broker.decide(first).pick, "b")
        self.assertEqual(broker.decide(self.request(key="two")).pick, "c")
        self.assertEqual(broker.last_error, "choice records not written (OperationalError)")
        self.assertTrue(broker._persist)

    def test_a_down_endpoint_falls_back_at_once_and_sends_nothing_more(self):
        broker = self.broker()
        request = self.request()
        self.assertIsNone(broker.decide(request, wait=30.0))
        self.replies.append(ConnectionRefusedError())
        broker.step()
        self.assertEqual(broker.decide(request, wait=30.0).cause, "endpoint-down")
        sent = len(self.calls)
        # In the back-off a new question is never queued or waited for.
        for index in range(5):
            decision = broker.decide(self.request(key=f"k{index}"), wait=30.0)
            self.assertEqual((decision.pick, decision.cause), ("a", "endpoint-down"))
        self.assertEqual(broker.status()["queue"], 0)
        broker.step()
        self.assertEqual(len(self.calls), sent)
        # After it, the decision is asked again and answered.
        self.now = broker.backoff_until + 1
        self.assertIsNone(broker.decide(request, wait=30.0))
        self.replies.append((200, choice_answer("b")))
        broker.step()
        self.assertEqual(broker.decide(request, wait=30.0).pick, "b")
        self.assertIsNone(broker.backoff_until)

    def test_reasoning_is_never_the_pick_and_a_budget_spent_thinking_is_no_answer(self):
        broker = self.broker()
        # The live shape: reasoning, a bare </think>, then the JSON.
        orphan = self.request(key="orphan")
        broker.decide(orphan)
        self.replies.append((200, choice_answer(None, raw=(
            "Okay, let's see. Option c looks {great}.\n</think>\n\n"
            + json.dumps({"pick": "b", "reason": "sharper"})))))
        broker.step()
        self.assertEqual((broker.decide(orphan).pick, broker.decide(orphan).source),
                         ("b", "model"))
        # Reasoning in its own field is never the answer.
        split = self.request(key="split")
        broker.decide(split)
        self.replies.append((200, json.dumps({"choices": [{"message": {
            "role": "assistant", "content": json.dumps({"pick": "b", "reason": ""}),
            "reasoning_content": '{"pick": "c"}'}}]}).encode()))
        broker.step()
        self.assertEqual(broker.decide(split).pick, "b")
        # Reasoning took the whole budget: her rules' pick, with its own
        # cause; no error and no back-off, and the next question is sent.
        for index, (finish, message) in enumerate((
                ("length", {"content": "", "reasoning_content": "Let me weigh the boots"}),
                ("length", {"content": "Okay, let's see. The options are"}),
                # Reasoning only with a "stop": no answer, not endpoint-down.
                ("stop", {"content": None, "reasoning_content": "Hmm, the boots."}))):
            cut = self.request(key=f"cut-{index}")
            broker.decide(cut)
            self.replies.append((200, json.dumps({"choices": [{
                "finish_reason": finish,
                "message": {"role": "assistant", **message}}]}).encode()))
            broker.step()
            decision = broker.decide(cut)
            self.assertEqual((decision.pick, decision.source, decision.cause),
                             ("a", "rules", "no-answer"))
        self.assertIn("no-answer", choices.CAUSES)
        self.assertNotIn("no-answer", choices.RETRY_CAUSES)
        self.assertEqual((broker.errors, broker.backoff_until), (0, None))
        sent = len(self.calls)
        broker.decide(self.request(key="next"))
        broker.step()
        self.assertEqual(len(self.calls), sent + 1)

    def test_a_real_unreachable_endpoint_is_endpoint_down(self):
        broker = choices.ChoiceBroker("http://127.0.0.1:9/", clock=self.clock, timeout=2.0)
        request = self.request()
        broker.decide(request)
        broker.step()
        self.assertEqual(broker.decide(request).cause, "endpoint-down")
        self.assertTrue(broker.last_error.startswith("connection failed"))

    def test_the_queue_is_bounded_and_decide_never_does_io(self):
        broker = self.broker(queue_limit=2)
        with patch.object(broker, "transport", side_effect=AssertionError("I/O on decide")):
            for index in range(4):
                broker.decide(self.request(key=f"k{index}"))
        self.assertEqual((broker.status()["queue"], broker.dropped), (2, 2))
        dropped = [entry for entry in broker._entries.values() if entry.cause == "dropped"]
        self.assertEqual(len(dropped), 2)
        # A dropped question is asked again, never lost: the queue stays
        # bounded.
        self.assertEqual(broker.decide(self.request(key="k0")).cause, "pending")
        self.assertEqual(broker.status()["queue"], 2)

    def test_records_and_status(self):
        from .memory import BotMemory
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = BotMemory(Path(directory.name) / "memory.sqlite3", server="t", account="a")
        broker = self.broker(store=lambda: store, character=lambda: "Sera")
        request = self.request(kind="farm", key="next")
        broker.decide(request)
        self.replies.append((200, choice_answer("b", "closer to town")))
        self.now += 2
        broker.step()
        decision = broker.decide(request)
        broker.done(decision, "farming item b")
        # The same outcome again is not recorded twice.
        broker.decide(request)
        status = broker.status()
        self.assertEqual(status["counts"]["farm"], {"rules": 1, "model": 1})
        self.assertEqual(status["causes"]["farm"], {"pending": 1})
        newest = status["recent"][0]
        self.assertEqual({k: newest[k] for k in ("kind", "rules_pick", "model_pick", "pick",
                                                 "source", "reason", "did", "latency",
                                                 "cause", "overridden")},
                         {"kind": "farm", "rules_pick": "a", "model_pick": "b", "pick": "b",
                          "source": "model", "reason": "closer to town",
                          "did": "farming item b", "latency": 2.0, "cause": "",
                          "overridden": False})
        self.assertEqual([o["id"] for o in newest["options"]], ["a", "b", "c"])
        broker.flush()
        rows = store.choices("Sera")
        self.assertEqual([(r["source"], r["pick"], r["cause"]) for r in rows],
                         [("model", "b", ""), ("rules", "a", "pending")])
        self.assertEqual(rows[0]["did"], "farming item b")
        self.assertEqual(rows[0]["options"][1], {"id": "b", "label": "item b"})
        # The key is never in a record, a row or the status.
        self.assertNotIn(self.KEY, json.dumps(status))
        self.assertNotIn(self.KEY, json.dumps(rows))

    def test_the_dashboard_shows_choices_in_the_slow_poll(self):
        from .navigation import WorldGraph
        from .web_server import WebControlServer
        client = AtrinikClient(ClientConfig(character="Sera"))

        async def snapshot(include):
            server = WebControlServer(client, TaskEngine(client), WorldGraph(), "127.0.0.1", 0)
            return server.dashboard.snapshot(include)
        self.assertNotIn("choices", asyncio.run(snapshot({"interpreter"})))
        off = asyncio.run(snapshot({"choices"}))["choices"]
        self.assertEqual((off["active"], off["recent"]), (False, []))
        client.choices = self.broker()
        client.choices.decide(self.request())
        on = asyncio.run(snapshot({"choices"}))["choices"]
        self.assertEqual((on["active"], on["model"], on["queue"], on["recent"][0]["cause"]),
                         (True, "medium", 1, "pending"))
        client.choices = types.SimpleNamespace(status=lambda: 1 / 0)
        self.assertFalse(asyncio.run(snapshot({"choices"}))["choices"]["active"])
        static = Path(__file__).resolve().parent / "web_static"
        script, page = (static / "app.js").read_text(), (static / "index.html").read_text()
        self.assertIn("function renderChoices", script)
        slow_keys = re.search(r'const SLOW_KEYS = "([^"]*)"', script).group(1).split(",")
        self.assertIn("choices", slow_keys)
        self.assertIn('id="choices-summary"', page)

    def test_choices_never_read_hypotheses_or_reach_the_operator_or_filer(self):
        root = Path(__file__).resolve().parent
        for name in ("choices.py", "local_model.py"):
            source = (root / name).read_text()
            self.assertNotRegex(source, r"\.hypotheses\(|include_hypotheses")
            self.assertNotRegex(source, r"operator_assist|feedback_filer|/api/")
            imports = {name for pair in re.findall(
                r"^\s*from \.(\w*) import|^\s*from \. import (\w+)", source, re.M)
                for name in pair if name}
            self.assertLessEqual(imports, {"local_model", "planner"})


class OwnerOverrideTests(ChoiceTestCase):
    def test_an_owner_pick_wins_over_the_allowed_set_even_with_the_model_off(self):
        store = choices.OverrideStore()
        broker = choices.ChoiceBroker(overrides=store, clock=self.clock)
        request = self.request(bounds={"c": "cursed"})
        store.add(choices.OwnerOverride("gear", scope="slot", pick="c",
                                        expires_at=self.now + 60, note="try the cursed one"))
        decision = broker.decide(request)
        self.assertEqual((decision.pick, decision.source, decision.overridden, decision.reason),
                         ("c", "owner", True, "try the cursed one"))
        record, = broker.status()["recent"]
        self.assertEqual((record["source"], record["overridden"], record["override_id"]),
                         ("owner", True, store.list(self.now)[0].id))
        # Another scope, another kind: untouched.
        self.assertEqual(broker.decide(self.request(key="other")).pick, "a")
        self.assertEqual(broker.decide(self.request(kind="farm", key="slot")).pick, "a")
        # An id the choice does not have is no pick.
        store.add(choices.OwnerOverride("gear", scope="slot", pick="nope"))
        self.assertEqual(broker.decide(request).pick, "c")

    def test_an_override_expires_and_a_once_override_is_used_up(self):
        store = choices.OverrideStore()
        broker = self.broker(overrides=store)
        request = self.request()
        store.add(choices.OwnerOverride("gear", pick="b", expires_at=self.now + 10))
        self.assertEqual(broker.decide(request).source, "owner")
        self.now += 11
        after = broker.decide(request)
        self.assertEqual((after.pick, after.source), ("a", "rules"))
        self.assertEqual(store.list(self.now), [])
        store.add(choices.OwnerOverride("gear", pick="c", once=True,
                                        expires_at=self.now + 600))
        once = broker.decide(request)
        self.assertEqual(once.pick, "c")
        broker.done(once, "equipped item c")      # applied: used up
        self.assertEqual(broker.decide(request).source, "rules")

    def test_a_one_shot_is_used_up_only_by_a_decision_it_changed_and_applied(self):
        store = choices.OverrideStore()
        broker = choices.ChoiceBroker(overrides=store, clock=self.clock)
        request = self.request(bounds={"c": "cursed"})
        same = store.add(choices.OwnerOverride("gear", pick="a", once=True,
                                               expires_at=self.now + 60))
        decision = broker.decide(request)
        broker.done(decision, "equipped item a")
        self.assertIn(same, store.list(self.now))       # it changed nothing
        store.remove(same.id)
        other = store.add(choices.OwnerOverride("gear", pick="c", once=True,
                                                expires_at=self.now + 60))
        # Not applied (the call site dropped it): still there.
        self.assertEqual(broker.decide(request).pick, "c")
        self.assertEqual(broker.decide(request).pick, "c")
        self.assertIn(other, store.list(self.now))
        broker.done(broker.decide(request), "equipped item c")
        self.assertEqual(store.list(self.now), [])
        self.assertEqual(broker.decide(request).pick, "a")
        # A one-shot lift is used up by the model pick that used it.
        model = self.broker(overrides=store)
        lift = store.add(choices.OwnerOverride("gear", lift="cursed", once=True,
                                               expires_at=self.now + 60))
        model.decide(request)
        self.replies.append((200, choice_answer("c")))
        model.step()
        decision = model.decide(request)
        self.assertEqual((decision.pick, decision.once, decision.override_id),
                         ("c", True, lift.id))
        model.done(decision, "equipped item c")
        self.assertEqual(store.list(self.now), [])

    def test_the_model_picks_outside_the_set_only_where_the_owner_lifted_the_bound(self):
        store = choices.OverrideStore()
        broker = self.broker(overrides=store)
        request = self.request(bounds={"c": "cursed"})
        broker.decide(request)
        self.replies.append((200, choice_answer("c")))
        broker.step()
        self.assertEqual(broker.decide(request).cause, "out-of-set")
        lift = store.add(choices.OwnerOverride("gear", lift="cursed",
                                               expires_at=self.now + 60))
        self.assertEqual([o.id for o in broker.allowed(request)], ["a", "b", "c"])
        broker.decide(request)
        self.replies.append((200, choice_answer("c")))
        broker.step()
        decision = broker.decide(request)
        self.assertEqual((decision.pick, decision.source, decision.overridden,
                          decision.override_id), ("c", "model", True, lift.id))
        # The model never sets an override: its answer has no such field,
        # and nothing it says reaches the store.
        self.assertEqual(len(store.list(self.now)), 1)
        self.now += 61
        self.assertEqual(broker.decide(request).cause, "out-of-set")

    def test_threshold_overrides_last_while_live_and_her_own_lines_return(self):
        store = choices.OverrideStore()
        policy = SafetyPolicy()
        farm = types.SimpleNamespace(safety=SafetyPolicy())
        task = types.SimpleNamespace(safety=policy, child=types.SimpleNamespace(
            safety=SafetyPolicy(), child=types.SimpleNamespace(task=farm, navigation=None)))
        store.add(choices.OwnerOverride("threshold", lift="flee_below", value=0.2,
                                        expires_at=self.now + 30))
        choices.apply_threshold_overrides(choices.task_policies(task), store, self.now)
        self.assertEqual((policy.heal_below, policy.flee_below), (0.70, 0.2))
        self.assertEqual((task.child.safety.flee_below, farm.safety.flee_below), (0.2, 0.2))
        self.now += 31
        choices.apply_threshold_overrides(choices.task_policies(task), store, self.now)
        self.assertEqual((policy.heal_below, policy.flee_below, policy.owner_base),
                         (0.70, 0.55, None))
        # A policy that left the tree while it was changed gets her lines
        # back too.
        import collections
        changed = collections.OrderedDict()
        gone = SafetyPolicy()
        store.add(choices.OwnerOverride("threshold", lift="flee_below", value=0.1,
                                        expires_at=self.now + 30))
        choices.apply_threshold_overrides([gone], store, self.now, changed)
        self.assertEqual(gone.flee_below, 0.1)
        self.now += 31
        choices.apply_threshold_overrides([], store, self.now, changed)
        self.assertEqual((gone.flee_below, gone.owner_base, len(changed)), (0.55, None, 0))
        # Per line: an ended flee override restores flee out of the tree
        # while a live heal override keeps its own line.
        store.add(choices.OwnerOverride("threshold", lift="heal_below", value=0.2,
                                        expires_at=self.now + 60))
        flee = store.add(choices.OwnerOverride("threshold", lift="flee_below", value=0.1,
                                               expires_at=self.now + 30))
        choices.apply_threshold_overrides([gone], store, self.now, changed)
        self.assertEqual((gone.heal_below, gone.flee_below), (0.2, 0.1))
        store.remove(flee.id)
        choices.apply_threshold_overrides([], store, self.now, changed)
        self.assertEqual((gone.heal_below, gone.flee_below), (0.2, 0.55))
        self.now += 61
        choices.apply_threshold_overrides([], store, self.now, changed)
        self.assertEqual((gone.heal_below, gone.flee_below, gone.owner_base),
                         (SafetyPolicy().heal_below, 0.55, None))
        # A value out of range is clamped.
        store.add(choices.OwnerOverride("threshold", lift="heal_below", value=5.0))
        choices.apply_threshold_overrides([policy], store, self.now)
        self.assertEqual(policy.heal_below, 0.95)


class ChoiceSafetyTests(ChoiceTestCase):
    def critical_client(self):
        state = types.SimpleNamespace(stats={"hp": 50, "maxhp": 100, "food": 1000},
                                      inventory=[], items={}, equipment={})

        class FakeClient:
            pass
        client = FakeClient()
        client.state = state

        async def nothing(*args, **kwargs):
            return None
        client.set_combat = client.clear_actions = client.apply = client.fire = nothing
        return client

    def test_flee_still_happens_whatever_the_model_says(self):
        client = self.critical_client()
        client.choices = self.broker()
        # The model is asked and answers; her safety reads none of it.
        client.choices.decide(self.request())
        client.choices.step()
        policy = SafetyPolicy()
        self.assertFalse(asyncio.run(policy.enforce(client)))
        self.assertEqual(policy.flee_below, 0.55)
        engine = TaskEngine.__new__(TaskEngine)
        engine.client, engine.task = client, types.SimpleNamespace(safety=policy)
        engine._apply_owner_thresholds()
        self.assertFalse(asyncio.run(policy.enforce(client)))
        # Only the owner's override lowers the line, while it lasts.
        store = choices.OverrideStore()
        client.choices.overrides = store
        store.add(choices.OwnerOverride("threshold", lift="flee_below", value=0.3,
                                        expires_at=self.now + 5))
        store.add(choices.OwnerOverride("threshold", lift="heal_below", value=0.4,
                                        expires_at=self.now + 5))
        engine._apply_owner_thresholds()
        self.assertTrue(asyncio.run(policy.enforce(client)))
        self.now += 6
        engine._apply_owner_thresholds()
        self.assertFalse(asyncio.run(policy.enforce(client)))

    def test_a_worn_item_is_never_sold_and_a_protected_one_only_on_the_owners_word(self):
        from .equipment import GearExaminer
        from .tasks import InventoryPolicy
        worn = Item(1, flags=c.ITEM_APPLIED, item_type=c.TYPE_BOOTS, quality=80,
                    condition=90, name="sturdy boots")
        ring = Item(2, item_type=c.TYPE_RING, quality=80, condition=90, name="ring")
        book = Item(3, item_type=c.TYPE_BOOK, quality=80, condition=90, name="dull book")
        client = types.SimpleNamespace(state=types.SimpleNamespace(
            stats={"level": 10}, inventory=[worn, ring, book],
            items={1: worn, 2: ring, 3: book}))
        examiner = GearExaminer()
        examiner.policy = InventoryPolicy()
        # Worn: no conclusion is ever asked.
        self.assertEqual(examiner.rules_conclusion(client, worn), ("keep", {}))
        # Protected: selling is out of the set; junk: keeping is allowed.
        self.assertEqual(examiner.rules_conclusion(client, ring)[1]["sell"], "protected-item")
        self.assertEqual(examiner.rules_conclusion(client, book), (
            "sell", {"keep": "", "sell": "", "equip": "not-wearable"}))
        # Whatever a verdict says, a worn item is never junk.
        for verdict in ({"verdict": "sell", "overridden": False},
                        {"verdict": "sell", "overridden": True}):
            worn.extra["choice_verdict"] = {**verdict, "name": worn.name}
            self.assertFalse(JunkPolicy(tags=frozenset({1})).junk(worn))
        # The model's "sell" of a protected ring is ignored (out of set).
        client.choices = self.broker()
        examiner._ask_conclusion(client, ring, "That is ring.")
        self.replies.append((200, choice_answer("sell")))
        client.choices.step()
        examiner.settle_conclusions(client)
        self.assertNotIn("choice_verdict", ring.extra)
        self.assertFalse(JunkPolicy(tags=frozenset({2})).junk(ring))
        # The model may keep the junk book from her next sale.
        examiner._ask_conclusion(client, book, "That is dull book.")
        self.replies.append((200, choice_answer("keep", "might be lore")))
        client.choices.step()
        examiner.settle_conclusions(client)
        self.assertEqual(book.extra["choice_verdict"]["verdict"], "keep")
        self.assertFalse(JunkPolicy(sell_identified_junk=True).junk(book))
        self.assertTrue(JunkPolicy(sell_identified_junk=True).junk(
            Item(4, item_type=c.TYPE_BOOK, quality=80, condition=90, name="other book")))
        # The model agreeing with her rules writes no verdict.
        other = Item(7, item_type=c.TYPE_BOOK, quality=80, condition=90, name="old book")
        client.state.items[7] = other
        examiner._ask_conclusion(client, other, "That is old book.")
        self.replies.append((200, choice_answer("sell")))
        client.choices.step()
        examiner.settle_conclusions(client)
        self.assertNotIn("choice_verdict", other.extra)
        # Only the owner's override sells a protected item she does not wear.
        store = choices.OverrideStore()
        client.choices.overrides = store
        store.add(choices.OwnerOverride("conclusion", scope="2", pick="sell",
                                        expires_at=self.now + 60))
        examiner._ask_conclusion(client, ring, "That is ring.")
        self.assertEqual(ring.extra["choice_verdict"]["source"], "owner")
        self.assertTrue(JunkPolicy().junk(ring))


class ChoiceSaleTests(ChoiceTestCase):
    def test_a_keep_never_blocks_a_pattern_tags_sell_tags_or_owner_sale(self):
        from .equipment import GearExaminer
        from .tasks import InventoryPolicy
        sword = Item(8, item_type=c.TYPE_WEAPON, quality=60, condition=90, name="iron sword")
        spare = Item(9, item_type=c.TYPE_ARMOUR, quality=95, condition=90, name="fine mail")
        book = Item(10, item_type=c.TYPE_BOOK, quality=80, condition=90, name="dull book")
        client = types.SimpleNamespace(
            state=types.SimpleNamespace(stats={"level": 30}, inventory=[sword, spare, book],
                                        items={8: sword, 9: spare, 10: book}),
            choices=self.broker())
        examiner = GearExaminer()
        examiner.policy = InventoryPolicy()
        # A plain sword: her rules keep it (no junk), so the model's keep
        # agrees and writes nothing; a pattern still sells it.
        for item in (sword, spare, book):
            examiner._ask_conclusion(client, item, f"That is {item.name}.")
            self.replies.append((200, choice_answer("keep", "might be useful")))
            client.choices.step()
        examiner.settle_conclusions(client)
        self.assertNotIn("choice_verdict", sword.extra)
        self.assertTrue(JunkPolicy(("sword",)).junk(sword))
        self.assertTrue(JunkPolicy(tags=frozenset({8})).junk(sword))
        # Even a written keep only spares identified junk: never sell_tags
        # (spare gear no build uses), tags (an operator sale) or patterns.
        for item in (sword, spare):
            item.extra["choice_verdict"] = {"verdict": "keep", "source": "model",
                                            "name": item.name, "overridden": False}
        self.assertTrue(JunkPolicy(("sword",)).junk(sword))
        self.assertTrue(JunkPolicy(tags=frozenset({8})).junk(sword))
        self.assertTrue(JunkPolicy(sell_tags=frozenset({9})).junk(spare))
        # The junk book is spared from the junk branch alone.
        self.assertEqual(book.extra["choice_verdict"]["verdict"], "keep")
        self.assertFalse(JunkPolicy(sell_identified_junk=True).junk(book))
        self.assertTrue(JunkPolicy(("book",), sell_identified_junk=True).junk(book))


class RoutedChoiceTests(ChoiceTestCase):
    def gear_client(self):
        return gear_client()

    def test_gear_her_rules_pick_with_the_model_off(self):
        client = self.gear_client()
        self.assertTrue(asyncio.run(FarmTask().maintain_inventory(client)))
        self.assertEqual(client.applied, [2])

    def test_gear_the_model_picks_among_safe_upgrades_within_the_wait(self):
        client = self.gear_client()
        client.choices = self.broker()
        task = FarmTask()
        self.assertFalse(asyncio.run(task.maintain_inventory(client)))
        self.assertEqual(client.applied, [])
        client.choices.step()
        shown = json.loads(self.calls[-1][2]["messages"][1]["content"])
        # The cursed pair is never offered to the model.
        self.assertEqual({o["id"] for o in shown["options"]}, {"2", "3"})
        self.assertTrue(asyncio.run(task.maintain_inventory(client)))
        self.assertEqual(client.applied, [2])   # the default answer "a" is out of set
        client = self.gear_client()
        client.choices = self.broker()
        task = FarmTask()
        asyncio.run(task.maintain_inventory(client))
        self.replies.append((200, choice_answer("3", "lighter")))
        client.choices.step()
        self.assertTrue(asyncio.run(task.maintain_inventory(client)))
        self.assertEqual(client.applied, [3])
        self.assertEqual(client.choices.status()["recent"][0]["did"], "equipped sturdy boots")

    def test_gear_after_the_wait_her_rules_pick_and_an_owner_pick_outside_the_set(self):
        client = self.gear_client()
        client.choices = self.broker()
        task = FarmTask()
        self.assertFalse(asyncio.run(task.maintain_inventory(client)))
        self.now += FarmTask.GEAR_CHOICE_WAIT + 1
        self.assertTrue(asyncio.run(task.maintain_inventory(client)))
        self.assertEqual(client.applied, [2])
        # The owner may name the cursed boots her rules refuse.
        client = self.gear_client()
        store = choices.OverrideStore()
        client.choices = choices.ChoiceBroker(overrides=store, clock=self.clock)
        store.add(choices.OwnerOverride("gear", scope=str(c.TYPE_BOOTS), pick="4",
                                        expires_at=self.now + 60))
        self.assertTrue(asyncio.run(FarmTask().maintain_inventory(client)))
        self.assertEqual(client.applied, [4])

    def test_an_examine_override_applies_with_the_model_off(self):
        from .equipment import GearExaminer
        store = choices.OverrideStore()
        client = types.SimpleNamespace(state=None, choices=choices.ChoiceBroker(
            overrides=store, clock=self.clock))
        items = [Item(5, item_type=c.TYPE_BOOTS, name="boots"),
                 Item(6, item_type=c.TYPE_RING, name="ring")]
        store.add(choices.OwnerOverride("examine", scope="next", pick="6",
                                        expires_at=self.now + 60))
        self.assertEqual(GearExaminer()._routed_examine(client, items).tag, 6)

    def test_the_build_choice_through_the_circuit(self):
        from . import builds
        from .navigation import FarmCircuitTask
        circuit = FarmCircuitTask.__new__(FarmCircuitTask)
        circuit._build_name = "melee"
        ratings = {"melee": rated(100, 0.95), "aoe": rated(130, 0.97),
                   "bow": rated(200, 0.5)}
        choice = builds.Choice("aoe", reason="safest she can field")
        client = types.SimpleNamespace(state=None, choices=self.broker())
        # Asked; she keeps melee (allowed) for the wait.
        kept = circuit._routed_build(client, "/spot", ratings, choice, 0.0)
        self.assertEqual((kept.build, kept.reason.startswith("kept while")), ("melee", True))
        client.choices.step()
        shown = json.loads(self.calls[-1][2]["messages"][1]["content"])
        # The warned bow is never offered.
        self.assertEqual({o["id"] for o in shown["options"]}, {"melee", "aoe"})
        self.replies.append((200, choice_answer("melee", "no swap trip")))
        client.choices = self.broker()
        circuit._routed_build(client, "/spot", ratings, choice, 0.0)
        client.choices.step()
        picked = circuit._routed_build(client, "/spot", ratings, choice, 0.0)
        self.assertEqual((picked.build, picked.reason),
                         ("melee", "model's pick of the builds she can field: no swap trip"))
        # Within the hold her rules keep melee, and the others are bound:
        # no question.
        held = self.broker()
        client.choices = held
        import time as clock
        kept = builds.Choice("melee", reason="kept")
        self.assertIs(circuit._routed_build(client, "/spot", ratings, kept, clock.time()), kept)
        self.assertEqual(held.status()["queue"], 0)
        # The operator's own choice is never routed.
        operator = builds.Choice("bow", "bow", "operator's choice")
        self.assertIs(circuit._routed_build(client, "/spot", ratings, operator, 0.0), operator)
        # The owner may name the warned bow.
        store = choices.OverrideStore()
        client.choices = choices.ChoiceBroker(overrides=store, clock=self.clock)
        store.add(choices.OwnerOverride("build", scope="/spot", pick="bow",
                                        expires_at=self.now + 60))
        self.assertEqual(circuit._routed_build(client, "/spot", ratings, choice, 0.0).build,
                         "bow")

    def test_examine_order_and_farm_and_build_choices(self):
        from . import builds
        from .equipment import GearExaminer
        from .navigation import routed_farm_choice
        # Examine: the model's pick among the items she would examine.
        client = types.SimpleNamespace(state=None, choices=self.broker())
        items = [Item(5, item_type=c.TYPE_BOOTS, name="boots"),
                 Item(6, item_type=c.TYPE_RING, name="ring")]
        examiner = GearExaminer()
        self.assertIsNone(examiner._routed_examine(client, items))
        self.replies.append((200, choice_answer("6")))
        client.choices.step()
        self.assertEqual(examiner._routed_examine(client, items).tag, 6)
        # Farm: applied while she is on her way, kept once she farms.
        spots = [("xp", (("/a", "a"),), {"path": "/a", "name": "A", "xp_hour": 900}),
                 ("xp", (("/b", "b"),), {"path": "/b", "name": "B", "xp_hour": 850})]
        client = types.SimpleNamespace(state=None, choices=self.broker())
        self.assertIs(routed_farm_choice(client, None, spots[0], list(spots)), spots[0])
        self.replies.append((200, choice_answer("xp:/b")))
        client.choices.step()
        self.assertIs(routed_farm_choice(client, None, spots[0], list(spots),
                                         current_legs=spots[0][1], settled=False), spots[1])
        # On B now, her rules prefer it (her circuit first): no new question.
        sent = len(self.calls)
        self.assertIs(routed_farm_choice(client, None, spots[1], list(spots[::-1]),
                                         current_legs=spots[1][1], settled=True), spots[1])
        self.assertEqual(len(self.calls), sent)
        # Farming A, comparable: kept, and the choice without it asked ahead.
        other = types.SimpleNamespace(state=None, choices=self.broker())
        self.assertIs(routed_farm_choice(other, None, spots[0], list(spots),
                                         current_legs=spots[0][1], settled=True), spots[0])
        self.assertEqual(other.choices.status()["queue"], 0)   # one option left: none
        # An owner's one-shot pick holds while she farms that circuit, and
        # ends when she leaves it.
        store = choices.OverrideStore()
        owner = types.SimpleNamespace(state=None, choices=choices.ChoiceBroker(
            overrides=store, clock=self.clock))
        store.add(choices.OwnerOverride("farm", scope="next", pick="xp:/b", once=True,
                                        expires_at=self.now + 600))
        self.assertIs(routed_farm_choice(owner, None, spots[0], list(spots)), spots[1])
        self.assertEqual(store.list(self.now), [])
        self.assertIs(routed_farm_choice(owner, None, spots[0], list(spots),
                                         current_legs=spots[1][1], settled=True), spots[1])
        self.assertIs(routed_farm_choice(owner, None, spots[0], list(spots),
                                         current_legs=spots[0][1], settled=True), spots[0])
        self.assertIsNone(owner.farm_choice_pick)
        # A one-shot still holds only until its expiry.
        store.add(choices.OwnerOverride("farm", scope="next", pick="xp:/b", once=True,
                                        expires_at=self.now + 60))
        self.assertIs(routed_farm_choice(owner, None, spots[0], list(spots)), spots[1])
        self.now += 61
        self.assertIs(routed_farm_choice(owner, None, spots[0], list(spots),
                                         current_legs=spots[1][1], settled=True), spots[0])
        # Build: warned and held builds are bound; the operator's choice is
        # never routed.
        choice = builds.Choice("melee")
        ratings = {"melee": {"xp_hour": 100, "encounter_safety": 0.9},
                   "bow": {"xp_hour": 120, "encounter_safety": 0.8, "warn": True},
                   "aoe": {"xp_hour": 90, "encounter_safety": 0.95}}
        listed = builds.choice_options(ratings, choice, warn=lambda r: bool(r.get("warn")),
                                       rated=bool, current="melee")
        self.assertEqual({name: bound for name, bound, _ in listed},
                         {"melee": "", "aoe": "", "single": "unrated",
                          "bow": "unfinished-build"})
        held = builds.choice_options(ratings, choice, warn=lambda r: bool(r.get("warn")),
                                     rated=bool, current="melee", held=True)
        self.assertEqual(dict((n, b) for n, b, _ in held)["aoe"], "build-hold")
        self.assertEqual(builds.choice_options(ratings, builds.Choice("melee", "melee")), [])


if __name__ == "__main__":
    unittest.main()
