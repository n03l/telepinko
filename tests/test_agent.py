import datetime as dt
from unittest import mock
import base64
import httpx
import json
import os
import queue
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import agent  # noqa: E402

OWNER = {"number": "+41790000001", "uuid": "11111111-2222-3333-4444-555555555555"}
HOSTILE = "<img src=x onerror=alert(1)>\x1b[31m‮"


def env(**kw):
    e = {"sourceNumber": OWNER["number"], "sourceUuid": OWNER["uuid"], "dataMessage": {"message": "hi"}}
    e.update(kw)
    return {"envelope": e}


def owner_text(params, owner):
    """Text of a direct message from the owner, or None."""
    m = agent.owner_message(params, owner)
    return m["text"] if m and m["text"] else None


class OwnerFilter(unittest.TestCase):
    def test_owner_dm(self):
        self.assertEqual(owner_text(env(), OWNER), "hi")

    def test_owner_by_uuid_only_when_number_hidden(self):
        self.assertEqual(owner_text(env(sourceNumber=None), OWNER), "hi")

    def test_stranger(self):
        self.assertIsNone(owner_text(env(sourceNumber="+41799999999", sourceUuid="x"), OWNER))

    def test_mismatched_uuid(self):
        self.assertIsNone(owner_text(env(sourceUuid="99999999-2222-3333-4444-555555555555"), OWNER))

    def test_no_identity(self):
        self.assertIsNone(owner_text(env(sourceNumber=None, sourceUuid=None), OWNER))

    def test_spoofed_name(self):
        self.assertIsNone(owner_text(env(sourceNumber="+41799999999", sourceUuid=None,
                                               sourceName=OWNER["number"]), OWNER))

    def test_group(self):
        self.assertIsNone(owner_text(env(dataMessage={"message": "hi", "groupInfo": {"groupId": "g"}}),
                                           OWNER))

    def test_empty_and_malformed(self):
        for e in (env(dataMessage={"message": "  "}), env(dataMessage={"reaction": {}}), env(dataMessage="x"),
                  {"envelope": "x"}, None, [], {"envelope": {"syncMessage": {"sentMessage": {"message": "hi"}}}}):
            self.assertIsNone(owner_text(e, OWNER))


class FakeAutomations:
    """opencode's automation API in memory: GET/POST /api/experimental/automation, DELETE .../<id>."""

    def __init__(self):
        self.jobs, self.calls, self.n = {}, [], 0

    def __call__(self, method, path, json=None, **kw):
        self.calls.append((method, path, json))
        if method == "GET":
            return list(self.jobs.values())
        if method == "POST":
            if json["trigger"].get("at") == "yesterday":
                raise agent.OpencodeError("opencode POST /api/experimental/automation: HTTP 400: Invalid time", 400)
            self.n += 1
            a = {"id": f"aut_{self.n}", "status": "active", "nextDueAt": 1796457600000, "runCount": 0, **json}
            self.jobs[a["id"]] = a
            return a
        if method == "DELETE":
            self.jobs.pop(path.rsplit("/", 1)[1])
            return None
        raise AssertionError((method, path))


class Schedules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.conf = self.d / "config"
        self.conf.mkdir()
        self.oc = FakeAutomations()
        self.tb = self.toolbox("me")

    def tearDown(self):
        self.tmp.cleanup()

    def toolbox(self, oid):
        d = self.d / oid
        d.mkdir(exist_ok=True)
        tb = agent.Toolbox(self.d, d)
        tb.automations, tb.owner_id, tb.session_id = self.oc, oid, lambda: f"ses_{oid}"
        return tb

    def command(self, name):
        return next(agent.parse_job_command(self.d, a["action"]["command"]) for a in self.oc.jobs.values()
                    if a["name"].endswith("/" + name))

    def test_command_round_trips_hostile_prompts(self):
        nasty = "'; rm -rf ~ $(x) `y` \"q\" \\ \n-- --to bob " + HOSTILE
        self.assertIn("scheduled '-walk; x'", self.tb.set_schedule("-walk; x", "0 18 * * *", prompt=nasty))
        a = next(iter(self.oc.jobs.values()))
        self.assertEqual((a["name"], a["sessionID"], a["directory"], a["trigger"]),
                         ("me/-walk; x", "ses_me", str((self.d / "me").resolve()), {"type": "cron", "cron": "0 18 * * *"}))
        cmd = a["action"]["command"]
        self.assertTrue(cmd.startswith(agent.shlex.join(agent.job_prefix(self.d)) + " "))   # what session_rules allow
        self.assertEqual(agent.parse_job_command(self.d, cmd),
                         {"to": "me", "by": "", "name": "-walk; x", "prompt": nasty})
        for other in ("echo hi", cmd.replace("job", "send", 1), "'unclosed", ""):
            self.assertIsNone(agent.parse_job_command(self.d, other), other)
        self.assertIsNone(agent.parse_job_command(self.d / "other-agent", cmd))   # another agent's folder

    def test_tools_create_update_list_remove(self):
        tb = self.tb
        self.assertIn("(none)", tb.list_schedules())
        self.assertIn("scheduled 'walk': next run", tb.set_schedule("walk", "0  18 * * *", prompt="Remind about the walk"))
        self.assertIn("updated 'walk'", tb.set_schedule(" walk ", prompt="Walk the dog"))      # partial update
        self.assertEqual(len(self.oc.jobs), 1)
        a = next(iter(self.oc.jobs.values()))
        self.assertEqual(a["trigger"], {"type": "cron", "cron": "0 18 * * *"})
        self.assertEqual(self.command("walk")["prompt"], "Walk the dog")
        self.assertIn("updated 'walk'", tb.set_schedule("walk", at="in 20 minutes"))         # cron -> once
        self.assertEqual(next(iter(self.oc.jobs.values()))["trigger"], {"type": "at", "at": "in 20 minutes"})
        self.assertIn("walk (once, next ", tb.list_schedules())
        for args, kw in ((("new",), {}), (("new", "0 9 * * *"), {}), (("x", "* * * * *", None, "p"), {}),
                         (("x", "*/5 * * * *", None, "p"), {}), (("x", "0,10,20,30,40 * * * *", None, "p"), {}),
                         (("x", "0 9 * *", None, "p"), {}), (("x", "0 9 * * *", "in 1 hour", "p"), {}),
                         ((None,), {}), (("a\nb", "0 9 * * *", None, "p"), {}), (("x" * 65, "0 9 * * *", None, "p"), {}),
                         (("x", "0 9 * * *", None, "x" * 2001), {}), (("x", None, "yesterday", "p"), {}),
                         (("x", 5, None, "p"), {}), (("x", "0 9 * * *", None, 3), {})):
            self.assertTrue(tb.set_schedule(*args, **kw).startswith("error"), args)
        self.assertIn("Invalid time", tb.set_schedule("x", at="yesterday", prompt="p"))     # opencode's own check
        self.assertTrue(tb.remove_schedule("nope").startswith("error"))
        self.assertEqual(tb.remove_schedule("walk"), "removed")
        self.assertEqual(self.oc.jobs, {})
        for i in range(agent.LIMITS["jobs"]):
            self.assertFalse(tb.set_schedule(f"j{i}", "0,15,30,45 9 * * *", prompt="p").startswith("error"))
        self.assertIn("at most 20", tb.set_schedule("one-more", "0 9 * * *", prompt="p"))
        self.assertFalse(tb.set_schedule("j0", prompt="changed").startswith("error"))   # updating still works
        self.assertEqual(len(self.oc.jobs), 20)

    def test_failed_change_keeps_the_old_job(self):
        self.tb.set_schedule("walk", "0 18 * * *", prompt="p")
        self.assertIn("Invalid time", self.tb.set_schedule("walk", at="yesterday"))
        self.assertEqual(self.command("walk")["prompt"], "p")
        self.assertEqual(len(self.oc.jobs), 1)

    def test_jobs_made_elsewhere_are_not_ours(self):
        self.oc.jobs["aut_x"] = {"id": "aut_x", "name": "me/ui", "trigger": {"type": "cron", "cron": "0 9 * * *"},
                                 "action": {"type": "shell", "command": "echo hi"}}
        self.oc.jobs["aut_y"] = {"id": "aut_y", "name": "me/p", "action": {"type": "prompt", "prompt": "x"}}
        self.assertIn("(none)", self.tb.list_schedules())
        self.assertTrue(self.tb.remove_schedule("ui").startswith("error"))
        self.assertIn("aut_x", self.oc.jobs)

    def test_call_passes_schedule_arguments(self):
        out = self.tb.call("set_schedule", {"name": "a", "at": "2026-12-24T09:00", "prompt": "p", "evil": "x",
                                            "probability": 0.5})
        self.assertIn("scheduled 'a'", out)
        self.assertEqual(next(iter(self.oc.jobs.values()))["trigger"], {"type": "at", "at": "2026-12-24T09:00"})

    def test_opencode_errors_become_tool_errors(self):
        def down(*a, **k):
            raise agent.OpencodeError("opencode GET /api/experimental/automation: HTTP 500: boom", 500)
        self.tb.automations = down
        for out in (self.tb.list_schedules(), self.tb.set_schedule("a", "0 9 * * *", prompt="p"),
                    self.tb.remove_schedule("a")):
            self.assertIn("HTTP 500", out)

    def test_tools_hidden_without_automations(self):
        names = lambda tb: {sp["function"]["name"] for sp in tb.specs()}   # noqa: E731
        self.assertLessEqual(agent.Toolbox.SCHEDULE_TOOLS, names(self.tb))
        plain = agent.Toolbox(self.d, self.d)
        self.assertFalse(agent.Toolbox.SCHEDULE_TOOLS & names(plain))
        self.assertTrue(plain.set_schedule("a", "0 9 * * *", prompt="p").startswith("error"))
        a = make_agent({}, None, agent.Session(self.d / "s.json"), plain, self.conf)
        self.assertIn("never promise a reminder", a.system_prompt())
        a.toolbox = self.tb
        self.assertIn("# Scheduled jobs", a.system_prompt())
        self.assertNotIn("never promise a reminder", a.system_prompt())

    def kids(self):
        """An admin ("me") and two kids sharing one opencode, wired like run()."""
        tbs = {oid: self.toolbox(oid) for oid in ("me", "carol", "dan")}
        tbs["me"] = self.tb
        tbs["me"].other_owners = ["carol", "dan"]
        return tbs

    def test_admin_schedules_for_other_owners(self):
        tbs = self.kids()
        self.assertIn("scheduled 'puzzle-carol' for carol",
                      tbs["me"].set_schedule("puzzle-carol", "0 8 * * *", prompt="Send today's puzzle", to="carol"))
        self.assertIn("scheduled 'mine':", tbs["me"].set_schedule("mine", "0 8 * * *", prompt="p", to="me"))
        self.assertIn("for carol", tbs["me"].set_schedule("puzzle-carol", prompt="Send a harder puzzle"))  # keeps to
        self.assertEqual(self.command("puzzle-carol"),
                         {"to": "carol", "by": "me", "name": "puzzle-carol", "prompt": "Send a harder puzzle"})
        self.assertEqual(self.command("mine")["by"], "")
        for args in ({"to": "eve"}, {"to": 5}):
            self.assertTrue(tbs["me"].set_schedule("x", "0 9 * * *", prompt="p", **args).startswith("error"), args)
        # kids: no `to`; they see what the admin set for them but can't remove it, and don't see each other's
        self.assertIn("only the admin", tbs["carol"].set_schedule("x", "0 9 * * *", prompt="p", to="dan"))
        self.assertTrue(tbs["carol"].set_schedule("own", "0 9 * * *", prompt="p").startswith("scheduled"))
        self.assertTrue(tbs["dan"].set_schedule("own", "0 9 * * *", prompt="dan's").startswith("scheduled"))
        listing = tbs["carol"].list_schedules()
        self.assertIn("Set for you by another owner", listing)
        self.assertIn("puzzle-carol (cron \"0 8 * * *\", for carol, set by me", listing)
        self.assertNotIn("dan's", listing)
        self.assertIn("set for you by me", tbs["carol"].remove_schedule("puzzle-carol"))
        self.assertEqual(tbs["dan"].remove_schedule("own"), "removed")         # only dan's own, not carol's
        self.assertIn("own (", tbs["carol"].list_schedules())
        self.assertNotIn("own (", tbs["me"].list_schedules())

    def test_jobs_in_groups(self):
        tbs = self.kids()
        groups = {"Famiglia": "G1"}
        tbs["me"].find_group = lambda n: next(((g, "") for k, g in groups.items() if agent.fold(k) == agent.fold(n)),
                                              (None, "I'm not in a group named " + repr(n)))
        self.assertIn("for group:famiglia",
                      tbs["me"].set_schedule("hi", "0 8 * * *", prompt="Greet all", to="group:famiglia"))
        self.assertEqual(self.command("hi")["to"], "group:famiglia")
        for to in ("group:Nope", "group:", "group:a\x07b"):
            self.assertTrue(tbs["me"].set_schedule("x", "0 9 * * *", prompt="p", to=to).startswith("error"), to)
        self.assertIn("only the admin", tbs["carol"].set_schedule("x", "0 9 * * *", prompt="p", to="group:Famiglia"))

    def test_to_is_offered_only_to_the_admin(self):
        tbs = self.kids()
        props = lambda tb: next(sp for sp in tb.specs()   # noqa: E731
                                if sp["function"]["name"] == "set_schedule")["function"]["parameters"]["properties"]
        self.assertIn("to", props(tbs["me"]))
        self.assertNotIn("to", props(tbs["carol"]))
        prompt = lambda tb: make_agent({}, None, agent.Session(self.d / "s.json"), tb,   # noqa: E731
                                       self.conf).system_prompt()
        self.assertIn("carol, dan", prompt(tbs["me"]))
        self.assertNotIn("THEIR chat", prompt(tbs["carol"]))

    def test_job_op_queues_a_scheduled_turn(self):
        q = queue.Queue()
        self.assertEqual(agent.op_job({"text": "Send the puzzle", "to": "carol", "by": "me", "name": "puzzle"}, q),
                         {"ok": True})
        self.assertEqual(q.get_nowait(), {"kind": "schedule", "name": "puzzle", "text": "Send the puzzle",
                                          "owner": "carol", "by": "me"})
        self.assertTrue(agent.op_job({"text": "t", "to": "group:Famiglia", "name": "hi"}, q)["ok"])
        self.assertNotIn("by", q.get_nowait())
        for bad in ({"text": "t", "to": "", "name": "n"}, {"text": "", "to": "me", "name": "n"},
                    {"text": "t", "to": "me"}, {"text": "t", "to": "me", "name": "a\nb"},
                    {"text": "t", "to": "me", "name": "n", "by": "Bad Id"}, {"text": "t", "to": 5, "name": "n"},
                    {"text": "t", "to": "me", "name": "n", "by": ["me"]}):
            self.assertFalse(agent.op_job(bad, q)["ok"], bad)
        self.assertTrue(q.empty())

    def test_session_rules_allow_only_the_job_command(self):
        rules = agent.session_rules(["send_file"], self.d)
        allow = [r for r in rules if r["effect"] == "allow"]
        self.assertEqual(allow, [{"action": "shell", "resource": agent.shlex.join(agent.job_prefix(self.d)) + " *",
                                  "effect": "allow"}])
        self.assertIn({"action": "automation*", "resource": "*", "effect": "deny"}, rules)

    def test_check_refuses_the_old_config_file(self):
        root = self.d / "root"
        import shutil
        shutil.copytree(Path(agent.ROOT) / "example-agent" / "config", root / "config")
        with mock.patch.object(agent, "opencode_cli", return_value="/bin/true"):
            agent.check(root)
            (root / "config" / "schedules.toml").write_text("")
            with self.assertRaisesRegex(agent.ConfigError, "opencode automations"):
                agent.check(root)


class SessionTests(unittest.TestCase):
    def test_save_reload_and_corrupt(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "session.json"
            s = agent.Session(p)
            s.oc, s.notes = "ses_abc123", [HOSTILE]
            s.save()
            s2 = agent.Session(p)
            self.assertEqual((s2.oc, s2.notes), ("ses_abc123", [HOSTILE]))
            for bad in ("../../api/x", "ses_" + "a" * 100, 5, ["ses_a"], "ses_a/b"):   # used in opencode URLs
                p.write_text(json.dumps({"opencode": bad}))
                self.assertEqual(agent.Session(p).oc, "", bad)
            p.write_text("{not json")
            s3 = agent.Session(p)
            self.assertEqual((s3.oc, s3.notes), ("", []))
            self.assertTrue(any(f.startswith("session.corrupt-") for f in os.listdir(d)))

    def test_old_harness_history_is_kept_aside_once(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "session.json"
            p.write_text(json.dumps({"summary": "old", "messages": [{"role": "user", "content": "hi"}],
                                     "notes": ["n"], "refs": [{"ts": 5, "who": "me", "text": "t"}]}))
            s = agent.Session(p)
            self.assertEqual((s.oc, s.notes, len(s.refs)), ("", ["n"], 1))     # what the bridge still uses is kept
            s.save()
            self.assertIn('"summary": "old"', (Path(d) / "session.pre-opencode.json").read_text())
            self.assertNotIn("messages", p.read_text())


class ToolboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "state").mkdir()
        self.tb = agent.Toolbox(root, root / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def test_tables_are_exact(self):
        self.assertEqual(set(agent.Toolbox.TABLE), {"send_file", "post_story",
                                                       "message_owner", "list_schedules",
                                                       "set_schedule", "remove_schedule", "react", "quote_reply",
                                                       "create_poll", "vote_poll", "end_poll"})
        self.assertEqual({s["function"]["name"] for s in agent.Toolbox.SPECS}, set(agent.Toolbox.TABLE))
        self.assertEqual(set(agent.OPS), {"send", "prompt", "job"})
        self.assertEqual(set(agent.Bridge.OPS), {"tool", "context"})
        self.assertEqual({t["name"] for t in agent.plugin_tools()}, set(agent.Toolbox.TABLE))

    def test_call_dispatch(self):
        for name, args in (("__init__", {}), ("run_tool", {}), ("read_skill", {"name": "x"}), ("send_file", None),
                           ("send_file", {"bogus": 1})):
            self.assertTrue(self.tb.call(name, args).startswith("error"), name)
        self.tb.files.mkdir(parents=True, exist_ok=True)
        (self.tb.files / "x.txt").write_text("hi")
        self.tb.sender = lambda *a, **k: None
        self.assertEqual(self.tb.call("send_file", {"path": "files/x.txt"}), "sent")


class HistoryFile(unittest.TestCase):
    """The conversation's history.jsonl: what the model reads back instead of a search tool."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.state.mkdir()
        self.tb = agent.Toolbox(Path(self.tmp.name), self.state)

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_prompt_points_the_model_at_it(self):
        self.assertIn("history.jsonl", agent.RUNTIME)

    def test_writes_are_valid_lines_even_with_hostile_text(self):
        self.tb.log_history("owner", "a\nb \x00 <img src=x onerror=alert(1)>")
        entry = json.loads(self.tb.history_path.read_text(encoding="utf-8"))
        self.assertEqual(entry["who"], "owner")
        self.assertIn("<img", entry["text"])                      # stored as data, never interpreted
        self.tb.log_history("owner", "  \n  ")                   # empty: not written
        self.assertEqual(len(self.tb.history_path.read_text().splitlines()), 1)


class Transcript(unittest.TestCase):
    """A voice message the model listened to leaves what it heard in the conversation's history."""

    def test_transcript_comes_from_the_shell_output_not_the_skill_help(self):
        steps = [
            {"type": "assistant", "content": [
                {"type": "tool", "name": "skill", "state": {"input": {"id": "transcribe"},
                                                            "content": [{"type": "text", "text": "# Skill: transcribe"}]}}]},
            {"type": "assistant", "content": [
                {"type": "tool", "name": "shell",
                 "state": {"input": {"command": "/x/skills/transcribe/run files/a.aac"},
                           "content": [{"type": "text", "text": "  Consigliami una canzone di Natale. "}]}}]},
        ]
        self.assertEqual(agent.Opencode._transcript(None, steps), "Consigliami una canzone di Natale.")
        self.assertEqual(agent.Opencode._transcript(None, []), "")
        other = [{"type": "assistant", "content": [
            {"type": "tool", "name": "shell", "state": {"input": {"command": "ls"},
                                                        "content": [{"type": "text", "text": "file"}]}}]}]
        self.assertEqual(agent.Opencode._transcript(None, other), "")

    def test_turn_writes_the_transcript_before_the_answer(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "state").mkdir()
            (root / "config").mkdir()
            (root / "config" / "SOUL.md").write_text("persona")
            llm = StubLLM([{"content": "Che bella idea!"}])
            llm.transcript = "Consigliami una canzone di Natale."
            tb = agent.Toolbox(root, root / "state")
            a = agent.Agent({}, agent.Session(root / "state" / "s.json"), tb, root / "config", llm)
            a.turn("[voice message files/a.aac]")
            lines = [json.loads(l) for l in (root / "state" / "history.jsonl").read_text().splitlines()]
            self.assertEqual([(e["who"], e["text"]) for e in lines],
                             [("owner", "[voice message files/a.aac]"),
                              ("owner", "[transcript] Consigliami una canzone di Natale."),
                              ("agent", "Che bella idea!")])
            self.assertIn("canzone", (root / "state" / "history.jsonl").read_text(encoding="utf-8"))


class ControlOps(unittest.TestCase):
    def test_rejects_bad_requests(self):
        q = queue.Queue()
        for raw in (b"x", b"[]", b'{"op":"shell"}', b'{"op":"__proto__"}', b'{"op":["send"]}',
                    b'{"op":"send","text":5}', b'{"op":"send","text":""}',
                    json.dumps({"op": "send", "text": "x" * 20000}).encode()):
            self.assertFalse(agent.handle_request(raw, q)["ok"], raw[:40])
        self.assertTrue(q.empty())

    def test_send_goes_through_queue(self):
        q = queue.Queue()

        def worker():
            item = q.get()
            item["reply"].put({"ok": True, "echo": item["text"]})

        threading.Thread(target=worker).start()
        self.assertEqual(agent.handle_request(b'{"op":"send","text":"hello"}', q), {"ok": True, "echo": "hello"})


class StubLLM:
    """The model, scripted: replies in the chat API's form ({"content", "tool_calls"}). It also plays opencode
    (Agent.harness): each step calls chat() with the system prompt and tool calls go through a real Bridge, as
    the plugin does. A failing chat() with files attached ("LLM error ...") is the model rejecting them."""

    def __init__(self, replies):
        self.replies, self.calls, self.dropped, self.compacted = list(replies), [], [], 0

    def chat(self, messages, tools=None):
        self.calls.append(messages)
        return self.replies.pop(0)

    def turn(self, a, text, files=()):
        bridge = agent.Bridge("tok")
        bridge.agent = a
        a.session.oc = a.session.oc or "ses_test"

        def ask(**req):
            return bridge.handle(json.dumps({"token": "tok", "session": a.session.oc, **req}).encode())
        history = [{"role": "user", "content": [{"type": "text", "text": text}, *files] if files else text}]
        for _ in range(8):
            try:
                msg = self.chat([{"role": "system", "content": ask(op="context")["text"]}, *history])
            except RuntimeError as e:
                if files and str(e).startswith("LLM error"):
                    raise agent.ModelError(str(e), "msg_rejected") from None
                raise
            calls = msg.get("tool_calls") or []
            if not calls:
                return (msg.get("content") or "").strip()
            history.append({"role": "assistant", "content": msg.get("content"), "tool_calls": calls})
            for c in calls:
                fn = c["function"]
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = None
                r = ask(op="tool", name=fn.get("name"), args=args)
                history.append({"role": "tool", "content": r.get("result") or r.get("error")})
        return "(stopped: too many tool steps)"

    def drop(self, a, message_id):
        self.dropped.append(message_id)

    def compact(self, a):
        self.compacted += 1
        return bool(a.session.oc)


def make_agent(cfg, llm, session, toolbox, conf):
    a = agent.Agent(cfg, session, toolbox, conf, llm)
    a.llm = llm                     # the stub plays the model and opencode; tests read its calls
    return a


def write_model(conf: Path, model: str = "google/m"):
    (conf / "opencode").mkdir(parents=True, exist_ok=True)
    (conf / "opencode" / "opencode.json").write_text(json.dumps({"model": model}))


class AgentTurn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for d in ("config", "skills", "tools", "state"):
            (self.root / d).mkdir()
        (self.root / "config" / "SOUL.md").write_text("persona " + HOSTILE)
        self.cfg = {}

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, replies):
        tb = agent.Toolbox(self.root, self.root / "state")
        tb.sender = lambda *a, **k: None
        return make_agent(self.cfg, StubLLM(replies), agent.Session(self.root / "state" / "s.json"), tb,
                           self.root / "config")

    def tool_call(self):
        """A tool call that works here: sending a file from the conversation's files/."""
        (self.root / "state" / "files").mkdir(parents=True, exist_ok=True)
        (self.root / "state" / "files" / "x.txt").write_text("hi")
        return {"id": "c1", "type": "function",
                "function": {"name": "send_file", "arguments": '{"path":"files/x.txt"}'}}

    def test_tool_loop(self):
        a = self.make([{"content": None, "tool_calls": [self.tool_call()]}, {"content": "done"}])
        self.assertEqual(a.turn("hello"), "done")
        self.assertIn("persona", a.llm.calls[0][0]["content"])
        self.assertIn("persona", a.llm.calls[1][0]["content"])      # fetched again for every model call
        self.assertEqual(a.llm.calls[1][-1]["content"], "sent")
        self.assertEqual(agent.Session(self.root / "state" / "s.json").oc, "ses_test")

    def test_bad_tool_arguments_and_step_cap(self):
        call = {"id": "c1", "function": {"name": "run_tool", "arguments": "{not json"}}
        a = self.make([{"tool_calls": [call]}] * 8)
        self.assertIn("too many tool steps", a.turn("go"))
        self.assertTrue(a.llm.calls[1][-1]["content"].startswith("error"))

    def test_failure_keeps_session_loadable(self):
        a = self.make([])
        a.session.notes = ["n"]
        with self.assertRaises(IndexError):
            a.turn("hello")
        self.assertEqual(agent.Session(self.root / "state" / "s.json").notes, [])   # folded into the failed turn

    def test_persona_is_reread_on_every_call(self):
        """config/*.md is live: no restart, no watcher — the prompt is rebuilt for each model call."""
        (self.root / "config" / "SOUL.md").write_text("I am A.")
        a = self.make([])
        self.assertIn("I am A.", a.system_prompt())
        (self.root / "config" / "SOUL.md").write_text("I am B.")
        self.assertIn("I am B.", a.system_prompt())
        self.assertNotIn("I am A.", a.system_prompt())

    def test_system_prompt_has_no_clock(self):
        a = self.make([])
        self.assertNotIn("Current time", a.system_prompt())   # a changing line would defeat the prompt cache
        with mock.patch.object(agent, "now_str", return_value="2030-01-01 00:00"):
            self.assertEqual(a.system_prompt(), self.make([]).system_prompt())

    def test_verbose_logs_prompt_calls_and_results(self):
        a = self.make([{"content": None, "tool_calls": [self.tool_call()]}, {"content": "done"}])
        with self.assertLogs("agent", level="DEBUG") as cm:
            a.turn("hello")
        out = "\n".join(cm.output)
        self.assertIn("system prompt", out)
        self.assertIn("persona", out)
        self.assertIn('tool call send_file: {"path": "files/x.txt"}', out)
        self.assertIn("tool result send_file", out)
        self.assertIn("assistant:\ndone", out)
        self.assertEqual(out.count("system prompt ("), 1)   # unchanged during the turn: logged once

    def test_not_verbose_by_default(self):
        a = self.make([{"content": None, "tool_calls": [self.tool_call()]}, {"content": "done"}])
        with self.assertLogs("agent", level="INFO") as cm:
            a.turn("hello")
        self.assertNotIn("system prompt", "\n".join(cm.output))
        self.assertIn("tool send_file", "\n".join(cm.output))

    def test_turn_is_written_to_the_history(self):
        """Both sides: what the owner wrote and what the agent answered, in order."""
        a = self.make([{"content": "done"}, {"content": "also"}, {"content": "NOTHING"}])
        a.turn("hello")
        a.turn("again")
        a.turn("and one with no reply")
        lines = [json.loads(l) for l in (self.root / "state" / "history.jsonl").read_text().splitlines()]
        self.assertEqual([(e["who"], e["text"]) for e in lines],
                         [("owner", "hello"), ("agent", "done"),
                          ("owner", "again"), ("agent", "also"),
                          ("owner", "and one with no reply")])   # NOTHING was never sent

    def test_notes_folded_into_next_turn(self):
        a = self.make([{"content": "ok"}])
        a.session.notes = ["sent from CLI"]
        a.turn("hi")
        self.assertIn("sent from CLI", a.llm.calls[0][-1]["content"])
        self.assertEqual(a.session.notes, [])

    def test_messages_sent_meanwhile_join_the_turn(self):
        a = self.make([{"content": "half an answer"}, {"content": "full answer"}])
        waiting = [["can you"], ["check X"], []]
        self.assertEqual(a.turn("hey", more=lambda: waiting.pop(0)), "full answer")
        first = a.llm.calls[0][-1]["content"]
        self.assertTrue(first.index("hey") < first.index("can you"))      # queued before the turn: one message
        again = a.llm.calls[1][-1]["content"]
        self.assertIn("check X", again)
        self.assertIn("previous answer was not sent", again)

    def test_joined_messages_after_tool_steps(self):
        a = self.make([{"tool_calls": [self.tool_call()]}, {"content": "a"}, {"content": "b"}])
        waiting = [[], ["also Y"], []]
        self.assertEqual(a.turn("go", more=lambda: waiting.pop(0)), "b")
        self.assertIn("also Y", a.llm.calls[2][-1]["content"])

    def test_reset_and_compact_commands(self):
        a = self.make([{"content": "hi"}])
        sig = FakeSignal({})
        agent._handle({"kind": "owner", "text": "/compact"}, a, sig)      # no conversation yet
        a.turn("hello")
        agent._handle({"kind": "owner", "text": "/compact"}, a, sig)
        agent._handle({"kind": "owner", "text": "/reset"}, a, sig)
        self.assertEqual(sig.sent[0], "Nothing to compact.")
        self.assertIn("summarised before my next answer", sig.sent[1])
        self.assertEqual(a.llm.compacted, 2)
        self.assertEqual(agent.Session(self.root / "state" / "s.json").oc, "")   # next turn: a new session


class Followups(unittest.TestCase):
    def test_takes_plain_texts_of_that_owner_in_order(self):
        q = queue.Queue()
        for it in ({"kind": "owner", "owner": "bob", "text": "b1"},
                   {"kind": "owner", "owner": "al", "text": "a1"},
                   {"kind": "schedule", "text": "job"},
                   {"kind": "owner", "owner": "al", "text": "a2"},
                   {"kind": "owner", "owner": "al", "text": "/reset"},
                   {"kind": "owner", "owner": "al", "text": "a3"}):
            q.put(it)
        self.assertEqual([it["text"] for it in agent.take_followups(q, "al")], ["a1", "a2"])
        self.assertEqual([it["text"] for it in q.queue], ["b1", "job", "/reset", "a3"])   # order kept
        self.assertEqual(agent.take_followups(q, "zed"), [])

    def test_files_and_story_replies_do_not_join(self):
        for it in ({"kind": "owner", "owner": "al", "text": "x", "attachments": [{"id": "1"}]},
                   {"kind": "owner", "owner": "al", "text": "x", "story": 5},
                   {"kind": "owner", "owner": "al", "text": "  "},
                   {"kind": "cli_prompt", "owner": "al", "text": "x"}):
            self.assertFalse(agent.joins_turn(it, "al"))


class AvatarTests(unittest.TestCase):
    JPG = b"\xff\xd8\xff\xe0jpegdata"
    PNG = b"\x89PNG\r\n\x1a\npngdata"

    def test_pick_newest_valid(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.assertIsNone(agent.pick_avatar(d))
            (d / "avatar.jpg").write_bytes(self.JPG)
            os.utime(d / "avatar.jpg", (1000, 1000))
            self.assertEqual(agent.pick_avatar(d)[0].name, "avatar.jpg")
            (d / "avatar.png").write_bytes(self.PNG)
            self.assertEqual(agent.pick_avatar(d)[0].name, "avatar.png")
            (d / "avatar.png").write_bytes(HOSTILE.encode())           # wrong content type
            self.assertEqual(agent.pick_avatar(d)[0].name, "avatar.jpg")
            (d / "avatar.jpg").unlink()
            os.symlink("/etc/hostname", d / "avatar.jpg")              # symlinks ignored
            self.assertIsNone(agent.pick_avatar(d))

    def test_template_is_separate_from_the_profile_avatar(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "avatar-template.jpg").write_bytes(self.JPG)
            self.assertIsNone(agent.pick_avatar(d))                     # never the Signal profile picture
            self.assertEqual(agent.pick_avatar(d, agent.TEMPLATE_MAGIC)[0].name, "avatar-template.jpg")
            (d / "avatar-template.jpg").write_bytes(HOSTILE.encode())   # wrong content type
            self.assertIsNone(agent.pick_avatar(d, agent.TEMPLATE_MAGIC))

    def test_watcher_uploads_only_on_change(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "avatar.jpg").write_bytes(self.JPG)
            uploads = []

            class FakeSignal:
                def update_avatar(self, path):
                    uploads.append(path.read_bytes())

            stop = []
            orig_sleep = agent.time.sleep

            def fake_sleep(_):
                stop.append(1)
                if len(stop) == 2:
                    (d / "avatar.jpg").write_bytes(self.JPG + b"v2")
                if len(stop) >= 4:
                    raise KeyboardInterrupt

            agent.time.sleep = fake_sleep
            try:
                with self.assertRaises(KeyboardInterrupt):
                    agent.avatar_watcher(FakeSignal(), d, d / "avatar.sha256")
            finally:
                agent.time.sleep = orig_sleep
            self.assertEqual(uploads, [self.JPG, self.JPG + b"v2"])

    def test_watcher_sets_profile_name_once(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            names = []

            class FakeSignal:
                fail = True

                def update_name(self, name):
                    if self.fail:                      # first try: signal-cli not up yet
                        self.fail = False
                        raise RuntimeError("signal-cli is not running")
                    names.append(name)

            rounds = []
            orig_sleep = agent.time.sleep

            def fake_sleep(_):
                rounds.append(1)
                if len(rounds) >= 4:
                    raise KeyboardInterrupt

            agent.time.sleep = fake_sleep
            try:
                with self.assertRaises(KeyboardInterrupt):
                    agent.avatar_watcher(FakeSignal(), d, d / "avatar.sha256", 30, "Miss Pinko", d / "profile_name")
            finally:
                agent.time.sleep = orig_sleep
            self.assertEqual(names, ["Miss Pinko"])            # retried once, then not again
            self.assertEqual((d / "profile_name").read_text(), "Miss Pinko")


class Processes(unittest.TestCase):
    def test_check_command_runs(self):
        example = Path(agent.__file__).resolve().parent / "example-agent"
        self.assertEqual(agent.main(["-C", str(example), "check"]), 0)

    def test_server_url_is_the_local_one_or_nothing(self):
        """`opencode serve --stdio` announces its URL on the first line: only loopback is accepted."""
        self.assertEqual(agent.server_url(b'{"url":"http://127.0.0.1:4096"}\n'), "http://127.0.0.1:4096")
        for bad in (b"", b"nope", b'{"url":"http://0.0.0.0:4096"}', b'{"url":"http://evil.example:4096"}',
                    b'{"url":5}', b'{"url":"https://127.0.0.1:4096"}'):
            with self.assertRaises(RuntimeError, msg=bad):
                agent.server_url(bad)

    def test_children_die_with_the_bridge(self):
        """preexec_fn for signal-cli and opencode: a name that disappears silently breaks every start."""
        self.assertIsNone(agent._die_with_parent())


class FilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.root = Path(self.tmp.name)
        out = root / "state" / "files" / "2026-12-03" / "101500-speak-ab12cd"   # what a skill writes
        out.mkdir(parents=True)
        (out / "pic.png").write_text("hi\n")
        (out / "l").symlink_to("/etc/hostname")
        self.rel = "files/2026-12-03/101500-speak-ab12cd/pic.png"
        self.sent = []
        self.tb = agent.Toolbox(root, root / "state",
                                sender=lambda path, caption, **kw: self.sent.append((path, caption, kw)))

    def tearDown(self):
        self.tmp.cleanup()

    def test_skill_output_is_sendable(self):
        rel = self.rel
        self.assertEqual(self.tb.send_file(rel, "here"), "sent")
        self.assertEqual(self.sent[0][1], "here")
        self.assertEqual(self.tb.send_file(str(self.root / "state" / rel)), "sent")   # absolute, as skills print
        self.assertIn("only photos", self.tb.send_file(rel, view_once=True))    # "hi\n" is not really a PNG
        self.assertIn("caption", self.tb.send_file(rel, "x", view_once=True))
        self.assertIn("true or false", self.tb.send_file(rel, view_once="yes"))
        png = self.root / "state" / "files" / "p.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20)
        self.assertEqual(self.tb.send_file("files/p.png", view_once=True), "sent (view once)")
        self.assertEqual(self.sent[-1], (png.resolve(), "", {"view_once": True}))
        self.assertTrue(self.sent[0][0].is_relative_to((self.root / "state" / "files").resolve()))

    def test_send_file_rejections(self):
        link = self.rel.rsplit("/", 1)[0] + "/l"
        (self.root / "state" / "secret.txt").write_text("x")
        for bad in ("../config/config.toml", "/etc/hostname", "secret.txt", "files/../secret.txt", link,
                    str(self.root / "state" / "secret.txt"), "files/nope.png", "", None, 3, ["files"]):
            self.assertTrue(self.tb.send_file(bad).startswith("error"), bad)
        self.assertTrue(self.tb.send_file(self.rel, caption=5).startswith("error"))
        big = self.root / "state" / "files" / "big.bin"
        with open(big, "wb") as f:
            f.truncate(agent.LIMITS["send_file_bytes"] + 1)
        self.assertTrue(self.tb.send_file("files/big.bin").startswith("error"))
        self.assertEqual(self.sent, [])
        offline = agent.Toolbox(self.root, self.root / "state")
        self.assertIn("running agent", offline.send_file(self.rel))

    def test_agents_files_are_isolated(self):
        (self.root / "state2").mkdir()
        other = agent.Toolbox(self.root, self.root / "state2", sender=lambda *a: self.sent.append(a))
        for path in (self.rel, "../state/" + self.rel, str(self.root / "state" / self.rel)):
            self.assertTrue(other.send_file(path).startswith("error"), path)
        self.assertEqual(self.sent, [])

    def test_cleanup(self):
        files = self.root / "state" / "files"
        (self.root / "keep").mkdir()
        for name in ("2026-11-01", "2026-11-25", "2026-12-01", "notes", "2026-13-01"):
            (files / name).mkdir(parents=True)
        (files / "2026-11-02").symlink_to(self.root / "keep")
        n = agent.cleanup_files(files, 7, today=dt.date(2026, 12, 2))
        self.assertEqual(n, 1)
        self.assertEqual(sorted(p.name for p in files.iterdir()),
                         ["2026-11-02", "2026-11-25", "2026-12-01", "2026-12-03", "2026-13-01", "notes"])
        self.assertTrue((self.root / "keep").exists())   # symlink target untouched


def write_agent(root: Path, name: str = "", account: str = "+41790000009", extra: str = ""):
    """A root with one agent's config/. `name` is only for readability at the call site: a root holds one agent."""
    d = root / "config"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.toml").write_text(f'[signal]\naccount="{account}"\n[owner]\nnumber="+41790000001"\n'
                                   f'{extra}')
    write_model(d)
    return d


class RootTests(unittest.TestCase):
    """One agent per process: ROOT/config and ROOT/state, chosen with -C (default: the current directory)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_paths(self):
        write_agent(self.root)
        p = agent.Paths(self.root)
        self.assertEqual((p.root, p.name), (self.root.resolve(), self.root.name))
        self.assertEqual((p.conf, p.state, p.sock),
                         (self.root / "config", self.root / "state", self.root / "state" / "agent.sock"))
        p.make_state()
        self.assertEqual(p.state.stat().st_mode & 0o777, 0o700)

    def test_root_defaults_to_the_current_directory(self):
        write_agent(self.root)
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            with mock.patch.object(agent, "check") as chk, mock.patch("sys.stdout"):
                self.assertEqual(agent.main(["check"]), 0)
        finally:
            os.chdir(cwd)
        self.assertEqual(chk.call_args[0][0], self.root.resolve())

    def test_cli_takes_a_root(self):
        write_agent(self.root)
        with mock.patch.object(agent, "check") as chk, mock.patch("sys.stdout"):
            self.assertEqual(agent.main(["-C", str(self.root), "check"]), 0)
        self.assertEqual(chk.call_args[0][0], self.root.resolve())
        with mock.patch("sys.stdout"):
            self.assertEqual(agent.main(["--root", str(self.root / "nope"), "check"]), 2)   # missing config/

    def test_enabled_is_gone(self):
        write_agent(self.root, extra="[agent]\nenabled = false\n")
        with self.assertRaisesRegex(agent.ConfigError, "one process runs one agent"):
            agent.load_config(self.root / "config")

    def test_example_root_is_valid(self):
        example = Path(agent.__file__).resolve().parent / "example-agent"
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k"}):
            cfg = agent.check(example)
        self.assertNotIn("enabled", cfg["agent"])
        self.assertEqual(agent.main(["-C", str(example), "check"]), 0)

    def test_owner_state_is_separate(self):
        paths = agent.Paths(self.root)
        paths.make_state()
        self.assertEqual(paths.owner_state("me", "me"), paths.state)
        carol = paths.owner_state("carol", "me")
        self.assertEqual(carol, paths.state / "owners" / "carol")
        self.assertEqual(carol.stat().st_mode & 0o777, 0o700)


JPG = b"\xff\xd8\xff\xe0" + b"jpegdata"


class FakeSignal:
    def __init__(self, blobs):
        self.blobs, self.sent = blobs, []

    def fetch_attachment(self, att_id):
        if att_id not in self.blobs:
            raise RuntimeError("missing")
        return self.blobs[att_id]

    def send(self, text):
        self.sent.append(text)

    def typing(self, stop=False):
        pass


class Attachments(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.state.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_owner_message_with_attachments(self):
        atts = [{"id": "AbC123.jpg", "contentType": "image/jpeg", "filename": "IMG_1.jpg", "size": 10},
                {"id": "../etc/passwd"}, {"id": HOSTILE}, "x", {"id": 5}, {"id": "ok2", "size": -1}]
        m = agent.owner_message(env(dataMessage={"attachments": atts}), OWNER)
        self.assertEqual(m["text"], "")
        self.assertEqual([a["id"] for a in m["attachments"]], ["AbC123.jpg", "ok2"])
        self.assertIsNone(m["attachments"][1]["size"])
        many = [{"id": f"a{i}"} for i in range(30)]
        self.assertEqual(len(agent.owner_message(env(dataMessage={"attachments": many}), OWNER)["attachments"]),
                         agent.LIMITS["attachments"])
        self.assertIsNone(agent.owner_message(env(sourceNumber="+41799999999", sourceUuid=None,
                                                  dataMessage={"attachments": atts}), OWNER))
        self.assertIsNone(agent.owner_message(env(dataMessage={"attachments": atts, "groupV2": {"id": "g"}}),
                                              OWNER))
        self.assertIsNone(agent.owner_message(env(dataMessage={"attachments": [{"id": "../x"}]}), OWNER))

    def test_safe_filename(self):
        self.assertEqual(agent.safe_filename("../../etc/passwd", "text/plain", 1), "passwd")
        self.assertEqual(agent.safe_filename("", "image/jpeg", 2), "attachment-2.jpg")
        self.assertEqual(agent.safe_filename("...", "application/x-nope", 3), "attachment-3.bin")
        name = agent.safe_filename(HOSTILE + ".png", "image/png", 1)
        self.assertRegex(name, r"^[A-Za-z0-9._-]+$")

    def test_save_attachments(self):
        files = self.state / "files"
        atts = agent.parse_attachments([
            {"id": "a1", "contentType": "image/jpeg", "filename": "pic.jpg", "size": 12},
            {"id": "a2", "contentType": "image/jpeg", "filename": "pic.jpg"},
            {"id": "big", "contentType": "video/mp4", "filename": "v.mp4", "size": agent.LIMITS["inbound_bytes"] + 1},
            {"id": "gone", "contentType": "application/pdf", "filename": "doc.pdf"}])
        fetched = []
        fake = FakeSignal({"a1": JPG, "a2": JPG + b"2", "big": b"x"})
        lines, saved, problems = agent.save_attachments(
            atts, lambda i: fetched.append(i) or fake.fetch_attachment(i), files, self.state)
        saved = [p for p, _ in saved]
        self.assertEqual(len(problems), 2)
        self.assertEqual(fetched, ["a1", "a2", "gone"])                # oversized one never downloaded
        self.assertEqual([p.name for p in saved], ["pic.jpg", "2-pic.jpg"])
        self.assertTrue(all(p.is_relative_to(files) for p in saved))
        self.assertIn("larger than", lines[2])
        self.assertIn("could not be downloaded", lines[3])
        self.assertTrue(lines[0].startswith("- files/"))
        self.assertEqual(agent.media_type(saved[0]), "image/jpeg")
        self.assertEqual(agent.sniff(b"not really a jpeg"), None)       # judged by content, not name
        tb = agent.Toolbox(self.state.parent, self.state,
                           sender=lambda *a: None)
        self.assertEqual(tb.send_file(lines[0][2:].split(" (")[0]), "sent")

    def test_handle_shows_image_once_and_keeps_session_small(self):
        cfg = {}
        conf = Path(self.tmp.name) / "conf"
        conf.mkdir()
        tb = agent.Toolbox(self.state.parent, self.state)
        llm = StubLLM([{"content": "nice photo"}, {"content": "ok"}])
        a = make_agent(cfg, llm, agent.Session(self.state / "s.json"), tb, conf)
        fake = FakeSignal({"a1": JPG})
        agent.handle({"kind": "owner", "text": "look", "attachments": agent.parse_attachments(
            [{"id": "a1", "contentType": "image/jpeg", "filename": "p.jpg"}])}, a, fake)
        self.assertEqual(fake.sent, ["nice photo"])
        user = llm.calls[0][1]["content"]
        self.assertEqual(user[0]["type"], "text")
        self.assertIn("files/", user[0]["text"])
        self.assertTrue(user[1]["uri"].startswith("file://"))
        self.assertEqual(user[1]["name"], "p.jpg")
        self.assertNotIn("source", user[1])                        # opencode reads the file itself
        self.assertNotIn("base64", (self.state / "s.json").read_text())   # the bridge keeps no file data
        agent.handle({"kind": "owner", "text": "and now?"}, a, fake)
        self.assertTrue(all(isinstance(m["content"], str) for m in llm.calls[1][1:]))   # sent only once

    def test_attachment_only_message_is_not_a_command(self):
        a = mock.Mock()
        a.toolbox.files, a.toolbox.state = self.state / "files", self.state
        a.turn.return_value = "got it"
        fake = FakeSignal({"a1": JPG})
        agent.handle({"kind": "owner", "text": "", "attachments": agent.parse_attachments([{"id": "a1"}])}, a, fake)
        self.assertEqual(fake.sent, ["got it"])


PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


class PdfAndNotices(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.state.mkdir()
        self.conf = Path(self.tmp.name) / "conf"
        self.conf.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, replies):
        cfg = {}
        tb = agent.Toolbox(self.state.parent, self.state)
        return make_agent(cfg, StubLLM(replies), agent.Session(self.state / "s.json"), tb, self.conf)

    def send(self, a, blobs, atts, text=""):
        fake = FakeSignal(blobs)
        agent.handle({"kind": "owner", "text": text, "attachments": agent.parse_attachments(atts)}, a, fake)
        return fake

    def test_pdf_is_attached(self):
        for _ in range(1):                                     # opencode formats it for the provider
            a = self.make([{"content": "read it"}])
            fake = self.send(a, {"d": PDF}, [{"id": "d", "contentType": "application/pdf", "filename": "x.pdf"}])
            part = a.llm.calls[0][-1]["content"][1]
            self.assertTrue(part["uri"].startswith("file://"))
            self.assertEqual(fake.sent, ["read it"])

    def test_unreadable_files_are_reported(self):
        cases = [
            ({"id": "d", "contentType": "application/pdf", "filename": "fake.pdf"}, b"hello", "not a valid PDF"),
            ({"id": "d", "contentType": "image/heic", "filename": "IMG.heic"}, b"\x00\x00\x00\x18ftypheic",
             "image/heic files aren't supported"),
        ]
        for att, blob, why in cases:
            a = self.make([{"content": "ok"}])
            fake = self.send(a, {"d": blob}, [att])
            self.assertTrue(fake.sent[0].startswith("⚠️ I couldn't read:"), fake.sent)
            self.assertIn(why, fake.sent[0])
            self.assertIn("owner was already told", a.llm.calls[0][-1]["content"])
            self.assertIsInstance(a.llm.calls[0][-1]["content"], str)   # nothing attached
        with mock.patch.dict(agent.LIMITS, {"pdf_bytes": 10}):
            a = self.make([{"content": "ok"}])
            fake = self.send(a, {"d": PDF}, [{"id": "d", "contentType": "application/pdf", "filename": "big.pdf"}])
            self.assertIn("too large to read", fake.sent[0])
        a = self.make([{"content": "ok"}])
        fake = self.send(a, {}, [{"id": "gone", "contentType": "application/pdf", "filename": "x.pdf"}])
        self.assertIn("could not be downloaded", fake.sent[0])

    def test_other_file_types_are_refused_and_reported(self):
        for att, blob in (({"id": "d", "contentType": "text/csv", "filename": "t.csv"}, b"a,b\n1,2\n"),
                          ({"id": "d", "contentType": "image/jpeg", "filename": "x.jpg"}, b"MZ\x90\x00exe"),
                          ({"id": "d", "contentType": "application/zip", "filename": HOSTILE}, b"PK\x03\x04")):
            a = self.make([{"content": "ok"}])
            fake = self.send(a, {"d": blob}, [att])
            self.assertIn("aren't supported", fake.sent[0])
            self.assertNotIn("\x1b", fake.sent[0])
            self.assertEqual(fake.sent[1], "ok")
            self.assertIn("not saved, unsupported", a.llm.calls[0][-1]["content"])
            self.assertFalse(any(p.is_file() for p in (self.state / "files").rglob("*")))   # nothing stored

    def test_model_rejecting_the_pdf_is_reported_and_turn_continues(self):
        class RejectingLLM(StubLLM):
            def chat(self, messages, tools=None):
                self.calls.append(messages)
                if isinstance(messages[-1]["content"], list):
                    raise RuntimeError("LLM error HTTP 400: unsupported document")
                return {"content": "answered without it"}

        a = self.make([])
        a.llm = a.harness = RejectingLLM([])
        fake = self.send(a, {"d": PDF}, [{"id": "d", "contentType": "application/pdf", "filename": "x.pdf"}])
        self.assertIn("couldn't process x.pdf", fake.sent[0])
        self.assertEqual(fake.sent[1], "answered without it")
        self.assertIn("could not be read by the model", a.llm.calls[-1][-1]["content"])
        self.assertEqual(a.llm.dropped, ["msg_rejected"])          # out of the history, so later turns work
        a.llm = a.harness = StubLLM([])
        a.llm.chat = mock.Mock(side_effect=RuntimeError("LLM failed after retries: timeout"))
        fake = self.send(a, {"d": PDF}, [{"id": "d", "contentType": "application/pdf", "filename": "x.pdf"}])
        self.assertTrue(fake.sent[-1].startswith("⚠️ error"))           # other errors are not swallowed


ADTS = b"\xff\xf1\x58\x40\x31\xbf\xfc" + b"aacdata"


class Voice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.state.mkdir()
        self.conf = Path(self.tmp.name) / "conf"
        self.conf.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, replies):
        tb = agent.Toolbox(self.state.parent, self.state)
        return make_agent({}, StubLLM(replies), agent.Session(self.state / "s.json"), tb, self.conf)

    def voice(self, a, blob=ADTS, ctype="audio/aac"):
        fake = FakeSignal({"v": blob})
        agent.handle({"kind": "owner", "text": "", "attachments": agent.parse_attachments(
            [{"id": "v", "contentType": ctype, "filename": ""}])}, a, fake)
        return fake

    def test_sniff_audio(self):
        for head, ctype, want in ((ADTS, "", "audio/aac"),
                                  (b"\x00\x00\x00\x1cftypM4A \x00\x00", "", "audio/mp4"),
                                  (b"\x00\x00\x00\x1cftypisom\x00\x00", "audio/mp4", "audio/mp4"),
                                  (b"\x00\x00\x00\x1cftypisom\x00\x00", "video/mp4", None),
                                  (b"ID3\x04\x00", "", "audio/mpeg"), (b"\xff\xfb\x90\x00", "", "audio/mpeg"),
                                  (b"OggS\x00\x02", "", "audio/ogg"), (b"fLaC\x00", "", "audio/flac"),
                                  (b"RIFF\x00\x00\x00\x00WAVE", "", "audio/wav"), (JPG, "", "image/jpeg"),
                                  (b"MZ\x90\x00", "audio/aac", None), (b"", "", None)):
            self.assertEqual(agent.sniff(head[:12], ctype), want, head)

    def test_voice_message_is_saved_for_the_transcribe_skill(self):
        a = self.make([{"content": "noted"}])
        fake = self.voice(a)
        self.assertEqual(fake.sent, ["noted"])
        turn_msg = a.llm.calls[0][-1]["content"]
        self.assertIsInstance(turn_msg, str)                               # audio isn't attached: opencode drops it
        rel = re.search(r"\[voice message (files/\S+) \(audio/aac\): run the transcribe skill", turn_msg).group(1)
        self.assertEqual((self.state / rel).read_bytes(), ADTS)

    def test_voice_message_problems_are_reported(self):
        with mock.patch.dict(agent.LIMITS, {"audio_bytes": 4}):
            fake = self.voice(self.make([{"content": "ok"}]))
            self.assertIn("too large", fake.sent[0])
            self.assertEqual(fake.sent[1], "ok")
        fake = self.voice(self.make([{"content": "ok"}]), b"\x00\x00\x00\x1cftypisom\x00\x00", "video/mp4")
        self.assertIn("aren't supported", fake.sent[0])

    def test_nothing_reply_is_not_sent(self):
        for kind in ("owner", "cli_prompt"):
            a = self.make([{"content": "NOTHING"}])
            fake, q = FakeSignal({}), queue.Queue()
            agent.handle({"kind": kind, "text": "send me a voice message", "reply": q}, a, fake)
            self.assertEqual(fake.sent, [])
            self.assertTrue(q.get_nowait()["ok"])

    def test_send_file_marks_voice_notes(self):
        sig = agent.Signal({"signal": {"cli": "x", "config_dir": "", "account": "+41790000009", "max_chunk": 100},
                            "owners": {"owner": {"number": "+41790000001", "uuid": ""}}}, None, self.state / "log")
        calls = []
        sig._call = lambda method, params, timeout=60: calls.append(params)
        for name, blob in (("v.aac", ADTS), ("v.m4a", b"\x00\x00\x00\x1cftypM4A \x00\x00"), ("p.png", b"\x89PNG\r\n\x1a\n"),
                           ("v.wav", b"RIFF\x00\x00\x00\x00WAVE")):
            (self.state / name).write_bytes(blob)
            sig.send_file(self.state / name, "", "+41790000001")
        self.assertEqual([c.get("voiceNote", False) for c in calls], [True, True, False, False])
        sig.send_file(self.state / "p.png", "", "+41790000001", view_once=True)
        self.assertTrue(calls[-1]["viewOnce"])
        self.assertNotIn("viewOnce", calls[2])


class Locks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lock = Path(self.tmp.name) / "agent.lock"

    def tearDown(self):
        self.tmp.cleanup()

    def test_second_instance_refused(self):
        fd = agent.acquire_lock(self.lock, "agent a1")
        self.assertEqual(self.lock.read_text().strip(), str(os.getpid()))
        with self.assertRaises(SystemExit) as e:
            agent.acquire_lock(self.lock, "agent a1")              # another open file description: refused
        self.assertIn(f"already running (pid {os.getpid()}", str(e.exception))
        os.close(fd)
        os.close(agent.acquire_lock(self.lock, "agent a1"))        # free again once released

    def test_other_process_holds_it(self):
        import subprocess
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import agent; from pathlib import Path; "
                "agent.acquire_lock(Path(sys.argv[2]), 'x'); print('held', flush=True); time.sleep(30)")
        p = subprocess.Popen([sys.executable, "-c", code, str(Path(agent.__file__).parent), str(self.lock)],
                             stdout=subprocess.PIPE)
        try:
            self.assertEqual(p.stdout.readline().strip(), b"held")
            with self.assertRaises(SystemExit):
                agent.acquire_lock(self.lock, "agent a1")
        finally:
            p.kill()
            p.wait()
        os.close(agent.acquire_lock(self.lock, "agent a1"))        # released when the holder dies


class Misc(unittest.TestCase):
    def test_clean(self):
        self.assertNotIn("\x1b", agent.clean(HOSTILE))
        self.assertNotIn("‮", agent.clean(HOSTILE))

    def test_chunks(self):
        text = ("line\n" * 1000).strip()
        parts = agent.chunks(text, 100)
        self.assertTrue(all(len(p) <= 100 for p in parts))
        self.assertEqual("".join(parts).count("line"), 1000)
        self.assertEqual(agent.chunks("x" * 250, 100), ["x" * 100, "x" * 100, "x" * 50])

    def test_signal_markdown(self):
        md = agent.signal_markdown
        self.assertEqual(md("**bold** and *it* and _it_ ~~s~~ ||sp|| `c*o*de`"),
                         ("bold and it and it s sp c*o*de", [(0, 4, "BOLD"), (9, 11, "ITALIC"), (16, 18, "ITALIC"),
                                                             (19, 20, "STRIKETHROUGH"), (21, 23, "SPOILER"),
                                                             (24, 30, "MONOSPACE")]))
        self.assertEqual(md("**a *b* c**"), ("a b c", [(2, 3, "ITALIC"), (0, 5, "BOLD")]))
        self.assertEqual(md("# Title\n- one\n* two"), ("Title\n• one\n• two", [(0, 5, "BOLD")]))
        self.assertEqual(md("```py\nx = 1\n\ny\n```\nok"), ("x = 1\n\ny\nok", [(0, 5, "MONOSPACE"), (7, 8, "MONOSPACE")]))
        self.assertEqual(md("[site](https://e.org) [https://e.org](https://e.org)"),
                         ("site (https://e.org) https://e.org", []))
        for plain in ("snake_case_name", "2*3*4 = 24", "a * b * c", "\\*not italic\\*", "[x](javascript:alert(1))",
                      "| a | b |", "**", "***", "_", ""):
            self.assertEqual(md(plain)[1], [], plain)
        self.assertEqual(md("\\*lit\\*")[0], "*lit*")
        self.assertEqual(md(HOSTILE * 3)[0].count("\x1b"), (HOSTILE * 3).count("\x1b"))   # never crashes, keeps text
        # UTF-16 offsets, as Signal counts them: an emoji is two units
        plain, styles = md("😀 **hi**")
        self.assertEqual(agent.text_styles(plain, styles, 0, len(plain)), ["3:2:BOLD"])

    def test_send_splits_styles_across_chunks(self):
        sig = agent.Signal({"signal": {"cli": "x", "config_dir": "", "account": "+41790000009", "max_chunk": 10},
                            "owners": {"owner": {"number": "+41790000001", "uuid": ""}}}, None, Path("unused.log"))
        calls = []
        sig._call = lambda method, params, timeout=0: calls.append(params)
        sig.send("**abcdefghijklmno**", "+41790000001")
        self.assertEqual([(c["message"], c.get("textStyle")) for c in calls],
                         [("abcdefghij", ["0:10:BOLD"]), ("klmno", ["0:5:BOLD"])])
        calls.clear()
        sig.send("plain text\n\n**bold**", "+41790000001")
        self.assertEqual([(c["message"], c.get("textStyle")) for c in calls],
                         [("plain text", None), ("bold", ["0:4:BOLD"])])

    def test_config_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            conf = Path(d)
            p = conf / "config.toml"
            write_model(conf)
            for body in ('[signal]\naccount="+41790000009"\n',
                         '[signal]\naccount=""\n[owner]\nnumber="+41790000001"\n',
                         '[signal]\naccount="+41790000009"\n[owner]\nnumber="0791234"\n',
                         '[signal]\naccount="+41790000009"\n[owner]\nnumber="+41790000001"\n[llm]\nprovider="x"\n',
                         '[signal]\naccount="+41790000009"\n[owner]\nnumber=41790000001\n'):
                p.write_text(body)
                with self.assertRaises(agent.ConfigError, msg=body):
                    agent.load_config(conf)
            base = '[signal]\naccount="+41790000009"\n[owner]\nnumber="+41790000001"\n'
            for extra in ('[files]\nkeep_days=0\n', '[agent]\nverbose="yes"\n', '[opencode]\nport=70000\n'):
                p.write_text(base + extra)
                with self.assertRaises(agent.ConfigError, msg=extra):
                    agent.load_config(conf)
            for gone in ('[tools]\ntimeout=5\n', '[tool.speak]\nvoice="x"\n', '[agent]\ntools="*"\n',
                         '[agent]\nskills=["a"]\n', '[llm]\nmodel="m"\n'):     # old configs say where things went
                p.write_text(base + gone)
                with self.assertRaisesRegex(agent.ConfigError, "is gone", msg=gone):
                    agent.load_config(conf)
            p.write_text(base + '[agent]\nverbose=true\n')
            self.assertTrue(agent.load_config(conf)["agent"]["verbose"])
            self.assertEqual(agent.load_config(conf)["opencode"]["config_dir"], conf / "opencode")
            self.assertEqual(agent.load_config(conf)["opencode"]["port"], 0)   # any free port (pithos: see below)
            p.write_text(base + '[opencode]\nport=4096\n')                     # what `pithos --publish` needs
            self.assertEqual(agent.load_config(conf)["opencode"]["port"], 4096)
            p.write_text(base + '[opencode]\nconfig_dir="~/oc"\n')
            self.assertEqual(agent.load_config(conf)["opencode"]["config_dir"], Path.home() / "oc")
            p.write_text('[signal]\naccount="+41790000009"\n[owner]\nnumber="+41790000001"\n')
            self.assertEqual(agent.load_config(conf)["owner"]["number"], "+41790000001")


if __name__ == "__main__":
    unittest.main()


ME, CAROL = "aaaaaaaa-1111-2222-3333-444444444444", "bbbbbbbb-1111-2222-3333-444444444444"
OWNERS_TOML = (f'[signal]\naccount="+41790000009"\n[agent]\nadmin="me"\n'
               f'[owners.me]\nuuid="{ME.upper()}"\n[owners.carol]\nuuid="{CAROL}"\n')


def dm(uuid, text="hi"):
    return {"envelope": {"sourceUuid": uuid, "dataMessage": {"message": text}}}


class MultiOwner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conf = Path(self.tmp.name) / "config"
        self.conf.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def load(self, text):
        (self.conf / "config.toml").write_text(text)
        write_model(self.conf)
        return agent.load_config(self.conf)

    def test_owners_config(self):
        cfg = self.load(OWNERS_TOML)
        self.assertEqual(cfg["owners"], {"me": {"number": "", "uuid": ME}, "carol": {"number": "", "uuid": CAROL}})
        self.assertEqual(cfg["admin"], "me")

    def test_single_owner_still_works(self):
        cfg = self.load('[signal]\naccount="+41790000009"\n[owner]\nnumber="+41790000001"\n')
        self.assertEqual(list(cfg["owners"]), ["owner"])
        self.assertEqual(cfg["admin"], "owner")

    def test_bad_owner_configs(self):
        base = '[signal]\naccount="+41790000009"\n'
        bad = [
            base + f'[owners.me]\nuuid="{ME}"\n[owners.carol]\nuuid="{CAROL}"\n',                 # no default
            base + f'[agent]\nadmin="bob"\n[owners.me]\nuuid="{ME}"\n',                         # unknown admin
            base + f'[owners.me]\nuuid="{ME}"\n[owners.carol]\nuuid="{ME.upper()}"\n[agent]\nadmin="me"\n',
            base + f'[agent]\ndefault_owner="me"\n[owners.me]\nuuid="{ME}"\n',                 # renamed key
            base + f'[owner]\nuuid="{ME}"\n[owners.carol]\nuuid="{CAROL}"\n',                       # both styles
            base + '[owners.me]\nuuid="not-a-uuid"\n',
            base + '[owners.me]\n',                                                             # no identity
            base + f'[owners.Me]\nuuid="{ME}"\n',                                               # bad id
            base + f'[owners.me]\nuuid="{ME}"\nadmin=true\n',                                   # unknown key
            base + f'[owners.me]\nuuid=5\n',
            base + 'owners = "me"\n',
            base + '[owners]\n',
        ]
        for text in bad:
            with self.assertRaises(agent.ConfigError, msg=text):
                self.load(text)

    def test_match_owner(self):
        cfg = self.load(OWNERS_TOML)
        self.assertEqual(agent.match_owner(dm(ME), cfg["owners"])[0], "me")
        self.assertEqual(agent.match_owner(dm(CAROL.upper()), cfg["owners"])[0], "carol")
        self.assertEqual(agent.match_owner(dm("cccccccc-1111-2222-3333-444444444444"), cfg["owners"]), (None, None))

    def test_signal_only_messages_owners(self):
        cfg = self.load(OWNERS_TOML)
        sig = agent.Signal(cfg, lambda p: None, Path(self.tmp.name) / "log")
        calls = []
        sig._call = lambda method, params, timeout=30: calls.append((method, params))
        with self.assertRaises(RuntimeError):
            sig.send("x")                                       # no default recipient
        sig.send("x", ME)
        agent.Channel(sig, to=CAROL).send("y")
        self.assertEqual([c[1]["recipient"] for c in calls], [[ME], [CAROL]])
        with self.assertRaises(RuntimeError):
            sig.send("z", "+41790000777")
        with self.assertRaises(RuntimeError):
            sig.send_file(Path("x"), "", "cccccccc-1111-2222-3333-444444444444")
        self.assertEqual(len(calls), 2)

    def test_owner_md_only_for_that_owner(self):
        (self.conf / "SOUL.md").write_text("I am K.")
        (self.conf / "owners").mkdir()
        (self.conf / "owners" / "carol.md").write_text("Carol likes cats.")
        cfg = self.load(OWNERS_TOML)
        tb = agent.Toolbox(Path(self.tmp.name), Path(self.tmp.name) / "st")
        a = make_agent(cfg, StubLLM([]), agent.Session(None), tb, self.conf)
        self.assertNotIn("Carol likes cats", a.system_prompt())
        a.owner_md = self.conf / "owners" / "carol.md"
        self.assertIn("Carol likes cats", a.system_prompt())
        self.assertIn("I am K.", a.system_prompt())

    def test_jobs_and_ops_take_a_recipient(self):
        q = queue.Queue()
        for raw in (b'{"op":"send","text":"x","to":5}', b'{"op":"send","text":"x","to":"../x"}',
                    b'{"op":"prompt","text":"x","to":["carol"]}'):
            self.assertFalse(agent.handle_request(raw, q)["ok"], raw)
        self.assertTrue(q.empty())

        def worker():
            item = q.get()
            item["reply"].put({"ok": True, "owner": item["owner"]})

        threading.Thread(target=worker).start()
        self.assertEqual(agent.handle_request(b'{"op":"send","text":"x","to":"carol"}', q), {"ok": True, "owner": "carol"})


KENZO = "dddddddd-1111-2222-3333-444444444444"
GID = "A" * 43 + "="
OWNERS = {"me": {"number": "", "uuid": ME}, "carol": {"number": "+41790000002", "uuid": CAROL}}


def gmsg(sender=ME, text="hello", gtype="DELIVER", **extra):
    dmsg = {"message": text, "groupInfo": {"groupId": GID, "revision": 3, "type": gtype}, **extra}
    return {"envelope": {"sourceUuid": sender, "dataMessage": dmsg}}


class Groups(unittest.TestCase):
    me = {KENZO}
    names = ["Mister Kenzo", "Kenzo"]

    def parse(self, params):
        return agent.group_message(params, OWNERS, self.me, self.names)

    def test_parse_and_address(self):
        g = self.parse(gmsg(CAROL, "ciao a tutti"))
        self.assertEqual((g["group"], g["revision"], g["owner"], g["addressed"]), (GID, 3, "carol", False))
        self.assertTrue(self.parse(gmsg(ME, "kenzo, che ore sono?"))["addressed"])
        self.assertTrue(self.parse(gmsg(ME, "Hey KENZO!"))["addressed"])
        self.assertFalse(self.parse(gmsg(ME, "kenzoland is nice"))["addressed"])     # whole words only
        m = self.parse(gmsg(ME, "￼ what's up", mentions=[{"uuid": KENZO.upper(), "name": "MK", "start": 0, "length": 1}]))
        self.assertTrue(m["addressed"])
        self.assertEqual(m["text"], "@MK what's up")
        self.assertFalse(self.parse(gmsg(ME, "￼ hi", mentions=[{"uuid": CAROL, "name": "Carol"}]))["addressed"])
        self.assertTrue(self.parse(gmsg(ME, "yes", quote={"authorUuid": KENZO, "text": "x"}))["addressed"])
        self.assertFalse(self.parse(gmsg(ME, "yes", quote={"authorUuid": CAROL}))["addressed"])

    def test_ignored(self):
        self.assertIsNone(self.parse(gmsg("cccccccc-1111-2222-3333-444444444444", "kenzo hi")))   # not an owner
        self.assertIsNone(self.parse(gmsg(ME, "x", gtype="UPDATE")))
        self.assertIsNone(self.parse(gmsg(ME, "")))
        self.assertIsNone(self.parse(dm(ME)))                                                     # not a group
        bad = gmsg(ME)
        bad["envelope"]["dataMessage"]["groupInfo"]["groupId"] = "../../etc"
        self.assertIsNone(self.parse(bad))
        self.assertIsNone(agent.group_info(bad))
        for junk in (None, [], {"envelope": []}, {"envelope": {"dataMessage": {"groupInfo": "x"}}}):
            self.assertIsNone(agent.group_info(junk))
            self.assertIsNone(self.parse(junk))
        # DMs still never treat group messages as private
        self.assertIsNone(agent.owner_message(gmsg(ME), OWNERS["me"]))

    def test_verdict(self):
        def g(members, pending=(), requesting=()):
            return {"members": [{"uuid": u} for u in members], "pendingMembers": [{"uuid": u} for u in pending],
                    "requestingMembers": [{"uuid": u} for u in requesting]}
        v = lambda grp: agent.group_verdict(grp, OWNERS, self.me)
        stranger = "cccccccc-1111-2222-3333-444444444444"
        self.assertTrue(v(g([ME, CAROL, KENZO]))[0])
        self.assertTrue(v(g([ME], pending=[KENZO]))[0])                 # invited by an owner
        self.assertTrue(v({"members": [{"number": "+41790000002"}, {"uuid": KENZO}]})[0])   # matched by number
        self.assertFalse(v(g([ME, stranger, KENZO]))[0])
        self.assertIn("not one of my owners", v(g([ME, stranger]))[1])
        self.assertFalse(v(g([ME, KENZO], pending=[stranger]))[0])
        self.assertFalse(v(g([ME, KENZO], requesting=[stranger]))[0])
        self.assertFalse(v(g([KENZO]))[0])                              # no owner in it
        self.assertFalse(v(g([ME]) | {"members": "x"})[0])
        self.assertFalse(v({"members": [{"uuid": ME}, {}]})[0])          # member without identity
        self.assertFalse(v(None)[0])

    def test_call_names(self):
        cfg = {"groups": {"names": []}, "signal": {"name": "Mister Kenzo"}}
        self.assertEqual(agent.call_names(cfg), ["Mister Kenzo", "Kenzo"])
        cfg["groups"]["names"] = ["K"]
        self.assertEqual(agent.call_names(cfg), ["K"])
        cfg = {"groups": {"names": []}, "signal": {"name": ""}}
        self.assertEqual(agent.call_names(cfg), [])

    def test_groups_config(self):
        with tempfile.TemporaryDirectory() as d:
            conf = write_agent(Path(d), "a")
            base = (conf / "config.toml").read_text()
            self.assertFalse(agent.load_config(conf)["groups"]["enabled"])          # off unless enabled
            (conf / "config.toml").write_text(base + '[groups]\nenabled = true\nnames = [" Kenzo "]\n')
            self.assertEqual(agent.load_config(conf)["groups"]["names"], ["Kenzo"])
            for bad in ('names = "Kenzo"', 'names = [5]', 'names = ["k"]', 'names = ["a\\u0007b"]',
                        'names = [' + ",".join(['"ab"'] * 9) + ']', 'enabled = "yes"'):
                (conf / "config.toml").write_text(base + "[groups]\n" + bad + "\n")
                with self.assertRaises(agent.ConfigError, msg=bad):
                    agent.load_config(conf)

    def test_signal_refuses_untrusted_groups(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = {"signal": {"cli": "x", "account": KENZO, "config_dir": "", "max_chunk": 100},
                   "owner": OWNERS["me"], "owners": OWNERS}
            sig = agent.Signal(cfg, lambda p: None, Path(d) / "log")
            calls = []
            sig._call = lambda method, params, timeout=30: calls.append((method, params)) or {}
            ch = agent.Channel(sig, group=GID)
            with self.assertRaises(RuntimeError):
                ch.send("hi")
            sig.trusted_groups.add(GID)
            ch.send("hi")
            self.assertEqual(calls, [("send", {"groupId": GID, "message": "hi"})])
            other = {"id": "B" * 43 + "=", "members": []}
            sig._call = lambda method, params, timeout=30: [other, {"id": GID}, "junk"]
            self.assertEqual(sig.list_groups(GID), [{"id": GID}])      # filtered even if signal-cli returns all
            self.assertEqual(len(sig.list_groups()), 2)
            sig._call = lambda method, params, timeout=30: calls.append((method, params)) or {}
            sig.quit_group(GID)
            self.assertNotIn(GID, sig.trusted_groups)
            with self.assertRaises(RuntimeError):
                ch.send("again")

    def test_guard(self):
        stranger = "cccccccc-1111-2222-3333-444444444444"

        class FakeSig:
            def __init__(self, groups):
                self.groups, self.trusted_groups, self.actions = groups, set(), []

            def list_groups(self, gid=None):
                return [g for g in self.groups if gid in (None, g["id"])]

            def accept_group(self, gid):
                self.actions.append(("accept", gid))

            def quit_group(self, gid):
                self.trusted_groups.discard(gid)
                self.actions.append(("quit", gid))

        notes = []
        invited = {"id": GID, "name": "Fam", "revision": 1, "isMember": False,
                   "members": [{"uuid": ME}], "pendingMembers": [{"uuid": KENZO}]}
        sig = FakeSig([invited])
        guard = agent.GroupGuard(sig, OWNERS, self.me, notes.append)
        guard.check_all()
        self.assertEqual(sig.actions, [("accept", GID)])
        self.assertIn(GID, sig.trusted_groups)
        self.assertEqual(guard.members[GID], ["me"])
        self.assertTrue(guard.trusted(GID, 1))                      # same revision: no re-check
        sig.groups = [{"id": GID, "name": "Fam <b>", "revision": 2, "isMember": True,
                       "members": [{"uuid": ME}, {"uuid": KENZO}, {"uuid": stranger}]}]
        self.assertFalse(guard.trusted(GID, 2))                     # new revision: a stranger joined
        self.assertEqual(sig.actions[-1], ("quit", GID))
        self.assertNotIn(GID, sig.trusted_groups)
        self.assertIn("not one of my owners", notes[-1])
        # invited into a group with a stranger: declined, never accepted
        sig2 = FakeSig([{"id": GID, "name": "X", "isMember": False, "members": [{"uuid": stranger}],
                         "pendingMembers": [{"uuid": KENZO}]}])
        agent.GroupGuard(sig2, OWNERS, self.me, notes.append).check_all()
        self.assertEqual(sig2.actions, [("quit", GID)])
        # leaving fails (e.g. only admin): stays untrusted, owner told
        sig3 = FakeSig([{"id": GID, "name": "X", "isMember": True, "members": [{"uuid": stranger}, {"uuid": ME}]}])
        sig3.quit_group = lambda gid: (_ for _ in ()).throw(RuntimeError("only admin"))
        self.assertFalse(agent.GroupGuard(sig3, OWNERS, self.me, notes.append).trusted(GID, 5))
        self.assertIn("could not leave", notes[-1])
        self.assertNotIn(GID, sig3.trusted_groups)

    def test_backlog_folded_into_next_turn(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = agent.load_config(write_agent(Path(d), "a"))
            tb = agent.Toolbox(Path(d), Path(d) / "st")
            llm = StubLLM([{"role": "assistant", "content": "ciao!"}])
            a = make_agent(cfg, llm, agent.Session(Path(d) / "s.json"), tb, Path(d) / "config")
            a.group_note = agent.GROUP_RUNTIME.format(name='"Fam"', owners="me, carol")
            sent = []
            ch = types_ns(send=sent.append, typing=lambda stop=False: None)
            for i in range(agent.LIMITS["backlog"] + 5):
                agent._handle({"kind": "group", "text": f"chat {i}", "owner": "carol", "addressed": False}, a, ch)
            self.assertEqual(llm.calls, [])                                    # no LLM call
            self.assertEqual(len(agent.Session(Path(d) / "s.json").backlog), agent.LIMITS["backlog"])
            agent._handle({"kind": "group", "text": "kenzo, ciao", "owner": "me", "addressed": True}, a, ch)
            self.assertEqual(sent, ["ciao!"])
            user = llm.calls[0][-1]["content"]
            self.assertIn("didn't need an answer", user)
            self.assertIn("[carol] chat 54", user)
            self.assertNotIn("chat 4\n", user)                                 # oldest dropped
            self.assertIn("[me] kenzo, ciao", user)
            self.assertIn('Signal group "Fam"', llm.calls[0][0]["content"])
            self.assertEqual(a.session.backlog, [])


def types_ns(**kw):
    import types
    return types.SimpleNamespace(**kw)


def story_dm(sender=ME, text="bello!", author=KENZO, ts=1700000000123, **extra):
    dmsg = {"message": text, "storyContext": {"authorUuid": author, "sentTimestamp": ts}, **extra}
    return {"envelope": {"sourceUuid": sender, "dataMessage": dmsg}}


class Stories(unittest.TestCase):
    me = {KENZO}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        cfg = agent.load_config(write_agent(self.d, "a"))
        self.tb = agent.Toolbox(self.d, self.d / "st")
        (self.d / "st" / "files" / "x").mkdir(parents=True)
        self.posted = []
        self.tb.story_poster = lambda path, about: self.posted.append((path, about)) or "posted"

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, data):
        p = self.d / "st" / "files" / "x" / name
        p.write_bytes(data)
        return f"files/x/{name}"

    def test_post_story_checks(self):
        ok = self.put("s.png", b"\x89PNG\r\n\x1a\n" + b"0" * 100)
        self.assertEqual(self.tb.call("post_story", {"path": ok, "about": "  hi \n there " + "x" * 400}), "posted")
        self.assertEqual(self.posted[0][1], "hi there " + "x" * 291)                  # collapsed, capped at 300
        bad = [
            {"path": ok},                                                              # no about
            {"path": ok, "about": 5},
            {"path": "/etc/passwd", "about": "a"},
            {"path": "files/../../../etc/passwd", "about": "a"},
            {"path": self.put("d.pdf", b"%PDF-1.4 x"), "about": "a"},
            {"path": self.put("h.heic", b"\x00\x00\x00\x18ftypheic"), "about": "a"},
            {"path": self.put("t.txt", b"hello"), "about": "a"},
        ]
        link = self.d / "st" / "files" / "x" / "l.png"
        link.symlink_to(self.d / "st" / "files" / "x" / "s.png")
        bad.append({"path": "files/x/l.png", "about": "a"})
        for args in bad:
            self.assertTrue(self.tb.call("post_story", args).startswith("error"), args)
        with mock.patch.dict(agent.LIMITS, {"story_bytes": 50}):
            self.assertTrue(self.tb.call("post_story", {"path": ok, "about": "a"}).startswith("error"))
        self.assertEqual(len(self.posted), 1)
        self.tb.story_poster = lambda path, about: (_ for _ in ()).throw(RuntimeError("not posted: stranger"))
        self.assertEqual(self.tb.call("post_story", {"path": ok, "about": "a"}), "error: not posted: stranger")

    def test_spec_only_when_available(self):
        names = lambda: {s["function"]["name"] for s in self.tb.specs()}
        self.assertIn("post_story", names())
        self.tb.story_poster = None
        self.assertNotIn("post_story", names())
        self.assertTrue(self.tb.call("post_story", {"path": "files/x", "about": "a"}).startswith("error"))

    def test_my_story_verdict(self):
        v = lambda c: agent.my_story_verdict(c, OWNERS, self.me)
        stranger = "cccccccc-1111-2222-3333-444444444444"
        self.assertTrue(v([{"uuid": ME}, {"uuid": CAROL.upper(), "number": None}])[0])
        self.assertTrue(v([{"uuid": ME}, {"uuid": stranger, "isBlocked": True}])[0])
        self.assertTrue(v([{"number": "+41790000002"}, {"uuid": KENZO}])[0])
        self.assertTrue(v([])[0])
        self.assertFalse(v([{"uuid": ME}, {"uuid": stranger}])[0])
        self.assertIn("isn't one of my owners", v([{"uuid": stranger, "isBlocked": False}])[1])
        self.assertFalse(v([{"uuid": ME}, {"name": "x"}])[0])
        for junk in (None, {}, "x", [5], [None]):
            self.assertFalse(v(junk)[0], junk)

    def test_signal_post_story(self):
        cfg = {"signal": {"cli": "x", "account": KENZO, "config_dir": "", "max_chunk": 100},
               "owner": OWNERS["me"], "owners": OWNERS}
        sig = agent.Signal(cfg, lambda p: None, self.d / "log")
        calls = []
        sig._call = lambda method, params, timeout=30: calls.append((method, params)) or {"timestamp": 42}
        self.assertEqual(sig.post_story(Path("/f/s.png")), 42)
        with self.assertRaises(RuntimeError):
            sig.post_story(Path("/f/s.png"), GID)                     # untrusted group
        sig.trusted_groups.add(GID)
        sig.post_story(Path("/f/s.png"), GID)
        self.assertEqual(calls, [("sendStory", {"attachment": "/f/s.png"}),
                                 ("sendStory", {"attachment": "/f/s.png", "groupId": GID})])
        sig._call = lambda method, params, timeout=30: {"timestamp": "x"}
        self.assertIsNone(sig.post_story(Path("/f/s.png")))

    def test_story_log(self):
        log_ = agent.StoryLog(self.d / "stories.json")
        self.assertEqual(log_.describe(1), "an earlier story of yours")
        log_.record(1700000000123, "my_story", "Buongiorno card")
        self.assertIn("Buongiorno card", log_.describe(1700000000123))
        self.assertEqual(log_.describe(999), "an earlier story of yours")
        for i in range(60):
            log_.record(i + 1, "my_story", f"s{i}")
        self.assertEqual(len(log_.load()), agent.LIMITS["stories_kept"])
        old = json.loads((self.d / "stories.json").read_text())
        old[0]["at"] = time_now() - 49 * 3600
        (self.d / "stories.json").write_text(json.dumps(old))
        self.assertEqual(len(log_.load()), agent.LIMITS["stories_kept"] - 1)        # older than 48 h dropped
        for junk in ("not json", "[1, {}, {\"at\": \"x\"}]", "{}", json.dumps([{"at": time_now(), "ts": -1,
                                                                                  "where": "m", "about": "a"}])):
            (self.d / "stories.json").write_text(junk)
            self.assertEqual(log_.load(), [])
        log_.record(None, "group", "\x1b[31mred")
        self.assertEqual(log_.load()[0]["ts"], None)
        self.assertNotIn("\x1b", (self.d / "stories.json").read_text())

    def test_reply_and_reaction_parsing(self):
        m = agent.owner_message(story_dm(), OWNERS["me"], self.me)
        self.assertEqual((m["text"], m["story"], m["reaction"]), ("bello!", 1700000000123, ""))
        self.assertNotIn("story", agent.owner_message(story_dm(author=CAROL), OWNERS["me"], self.me))  # Carol's story
        self.assertNotIn("story", agent.owner_message(story_dm(), OWNERS["me"]))     # stories off
        r = agent.owner_message(story_dm(text=None, reaction={"emoji": "❤️", "isRemove": False}),
                                OWNERS["me"], self.me)
        self.assertEqual((r["reaction"], r["story"], r["text"]), ("❤️", 1700000000123, ""))
        self.assertIsNone(agent.owner_message(story_dm(text=None, reaction={"emoji": "❤️", "isRemove": True}),
                                              OWNERS["me"], self.me))
        self.assertIsNone(agent.owner_message(story_dm(text=None, reaction={"emoji": 5}), OWNERS["me"], self.me))
        self.assertIsNone(agent.match_owner(story_dm("cccccccc-1111-2222-3333-444444444444"), OWNERS, self.me)[1])
        self.assertEqual(agent.match_owner(story_dm(CAROL), OWNERS, self.me)[0], "carol")
        # group story reply: addressed even without the name
        g = gmsg(ME, "che bello", storyContext={"authorUuid": KENZO, "sentTimestamp": 7})
        parsed = agent.group_message(g, OWNERS, self.me, ["Kenzo"], stories=True)
        self.assertEqual((parsed["addressed"], parsed["story"]), (True, 7))
        self.assertFalse(agent.group_message(g, OWNERS, self.me, ["Kenzo"])["addressed"])   # stories off

    def test_handle_reply_and_reaction(self):
        cfg = agent.load_config(self.d / "config")
        llm = StubLLM([{"role": "assistant", "content": "grazie!"}])
        a = make_agent(cfg, llm, agent.Session(self.d / "s.json"), self.tb, self.d / "config")
        a.stories = agent.StoryLog(self.d / "stories.json")
        a.stories.record(55, "my_story", "Buongiorno card")
        sent = []
        ch = types_ns(send=sent.append, typing=lambda stop=False: None)
        agent._handle({"kind": "story_reaction", "text": "", "story": 55, "reaction": "❤️", "owner": "carol"}, a, ch)
        self.assertEqual((llm.calls, sent), ([], []))                                # no LLM call, no message
        agent._handle({"kind": "owner", "text": "bellissimo", "story": 55}, a, ch)
        user = llm.calls[0][-1]["content"]
        self.assertIn("[carol] reacted ❤️ to your story posted", user)
        self.assertIn("[reply to your story posted", user)
        self.assertIn("Buongiorno card]\nbellissimo", user)
        self.assertIn("# Stories", llm.calls[0][0]["content"])
        self.assertIn("ALL your owners", llm.calls[0][0]["content"])
        self.assertEqual(sent, ["grazie!"])


def time_now():
    import time
    return time.time()


class Typing(unittest.TestCase):
    class Rec:
        def __init__(self):
            self.events, self.lock = [], threading.Lock()

        def typing(self, stop=False):
            with self.lock:
                self.events.append("stop" if stop else "on")

        def send(self, text):
            with self.lock:
                self.events.append("send")

    def test_refreshed_during_a_long_turn_and_cleared_by_the_reply(self):
        import time
        rec = self.Rec()

        class SlowLLM(StubLLM):
            def chat(self, messages, tools=None):
                time.sleep(0.35)
                return super().chat(messages, tools)

        with tempfile.TemporaryDirectory() as d:
            cfg = agent.load_config(write_agent(Path(d), "a"))
            tb = agent.Toolbox(Path(d), Path(d) / "st")
            a = make_agent(cfg, SlowLLM([{"role": "assistant", "content": "ok"}]), agent.Session(None), tb,
                            Path(d) / "config")
            with mock.patch.object(agent, "TYPING_REFRESH_S", 0.1):
                agent._handle({"kind": "owner", "text": "hi"}, a, rec)
        self.assertGreaterEqual(rec.events.count("on"), 3)             # re-sent while the turn ran
        self.assertEqual(rec.events[-2:], ["on", "send"])              # no refresh after the reply...
        self.assertNotIn("stop", rec.events)                           # ...which clears it (no Android jump)

    def test_stopped_when_there_is_no_text_reply(self):
        rec = self.Rec()
        with tempfile.TemporaryDirectory() as d:
            cfg = agent.load_config(write_agent(Path(d), "a"))
            tb = agent.Toolbox(Path(d), Path(d) / "st")
            a = make_agent(cfg, StubLLM([{"role": "assistant", "content": "NOTHING"}]), agent.Session(None), tb,
                            Path(d) / "config")
            agent._handle({"kind": "owner", "text": "hi"}, a, rec)
        self.assertEqual(rec.events, ["on", "stop"])

    def test_stopped_on_error(self):
        rec = self.Rec()

        class Boom(StubLLM):
            def chat(self, messages, tools=None):
                raise RuntimeError("LLM down")

        with tempfile.TemporaryDirectory() as d:
            cfg = agent.load_config(write_agent(Path(d), "a"))
            tb = agent.Toolbox(Path(d), Path(d) / "st")
            a = make_agent(cfg, Boom([]), agent.Session(None), tb, Path(d) / "config")
            agent._handle({"kind": "owner", "text": "hi"}, a, rec)
        self.assertEqual(rec.events.count("stop"), 1)
        self.assertLess(rec.events.index("stop"), rec.events.index("send"))    # error message after the stop

    def test_no_typing_for_commands_and_unaddressed_group_messages(self):
        rec = self.Rec()
        with tempfile.TemporaryDirectory() as d:
            cfg = agent.load_config(write_agent(Path(d), "a"))
            tb = agent.Toolbox(Path(d), Path(d) / "st")
            a = make_agent(cfg, StubLLM([]), agent.Session(None), tb, Path(d) / "config")
            agent._handle({"kind": "owner", "text": "/help"}, a, rec)
            agent._handle({"kind": "group", "text": "chat", "owner": "me", "addressed": False}, a, rec)
        self.assertEqual(rec.events, ["send"])


class Commands(unittest.TestCase):
    def test_help_and_followups_reach_the_turn(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = agent.load_config(write_agent(Path(d), "a"))
            tb = agent.Toolbox(Path(d), Path(d) / "st")
            a = make_agent(cfg, StubLLM([{"content": "both"}]), agent.Session(Path(d) / "st" / "s.json"), tb,
                            Path(d) / "config")
            sig = FakeSignal({})
            (Path(d) / "st").mkdir()
            agent._handle({"kind": "owner", "text": "/help"}, a, sig)
            waiting = [[{"kind": "owner", "text": "and X"}], []]
            agent._handle({"kind": "owner", "text": "hey"}, a, sig, more=lambda: waiting.pop(0))
        self.assertIn("/reset clears the conversation", sig.sent[0])
        self.assertEqual(sig.sent[1], "both")
        self.assertIn("and X", a.llm.calls[0][-1]["content"])


class OnlyOwnersCanBeContacted(unittest.TestCase):
    """Every signal-cli call goes through Signal._check: only owners and owner-only groups can be reached."""
    STRANGER = "cccccccc-1111-2222-3333-444444444444"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = {"signal": {"cli": "x", "account": KENZO, "config_dir": "", "max_chunk": 100},
               "owner": OWNERS["me"], "owners": OWNERS}
        self.sig = agent.Signal(cfg, lambda p: None, Path(self.tmp.name) / "log")

    def tearDown(self):
        self.tmp.cleanup()

    def refused(self, method, params):
        with self.assertRaises(RuntimeError) as cm:
            self.sig._call(method, params)
        self.assertNotIn("not running", str(cm.exception), (method, params))   # stopped before signal-cli

    def passes(self, method, params):
        with self.assertRaisesRegex(RuntimeError, "not running"):                # got past the check
            self.sig._call(method, params)

    def test_method_table_is_exact(self):
        self.assertEqual(set(agent.SIGNAL_METHODS), {
            "send", "sendTyping", "sendStory", "getAttachment", "updateProfile", "listGroups", "listContacts",
            "updateGroup", "quitGroup", "block", "unblock", "sendReaction", "sendPollCreate", "sendPollVote",
            "sendPollTerminate"})

    def test_polls_only_for_owners(self):
        self.passes("sendPollCreate", {"recipient": [ME], "question": "q", "option": ["a", "b"], "noMulti": True})
        self.refused("sendPollCreate", {"recipient": [self.STRANGER], "question": "q", "option": ["a", "b"]})
        self.refused("sendPollCreate", {"groupId": GID, "question": "q", "option": ["a", "b"]})   # untrusted
        self.refused("sendPollCreate", {"question": "q", "option": ["a", "b"]})                  # no recipient
        self.refused("sendPollCreate", {"recipient": [ME], "question": "q", "option": ["a"], "evil": 1})
        self.passes("sendPollVote", {"recipient": [ME], "pollAuthor": ME, "pollTimestamp": 5, "option": [0],
                                     "voteCount": 1})
        self.refused("sendPollVote", {"recipient": [ME], "pollAuthor": self.STRANGER, "pollTimestamp": 5,
                                      "option": [0], "voteCount": 1})
        self.refused("sendPollVote", {"recipient": [ME], "pollTimestamp": 5, "option": [0], "voteCount": 1})
        self.passes("sendPollTerminate", {"recipient": [ME], "pollTimestamp": 5})
        self.refused("sendPollTerminate", {"pollTimestamp": 5})

    def test_reactions_and_quotes_only_for_owners_messages(self):
        self.passes("sendReaction", {"recipient": [ME], "emoji": "👍", "targetAuthor": ME, "targetTimestamp": 5})
        self.refused("sendReaction", {"recipient": [ME], "emoji": "👍", "targetAuthor": self.STRANGER,
                                      "targetTimestamp": 5})
        self.refused("sendReaction", {"recipient": [self.STRANGER], "emoji": "👍", "targetAuthor": ME,
                                      "targetTimestamp": 5})
        self.refused("sendReaction", {"emoji": "👍", "targetAuthor": ME, "targetTimestamp": 5})   # no recipient
        self.refused("sendReaction", {"recipient": [ME], "emoji": "👍", "targetTimestamp": 5})   # no author
        self.refused("sendReaction", {"groupId": GID, "emoji": "👍", "targetAuthor": ME, "targetTimestamp": 5})
        self.passes("send", {"recipient": [ME], "message": "x", "quoteTimestamp": 5, "quoteAuthor": ME,
                             "quoteMessage": "hi"})
        self.refused("send", {"recipient": [ME], "message": "x", "quoteTimestamp": 5,
                              "quoteAuthor": self.STRANGER, "quoteMessage": "hi"})

    def test_quote_goes_on_the_first_chunk_and_timestamps_come_back(self):
        calls = []
        with mock.patch.object(self.sig, "_call",
                               lambda m, p, *a: calls.append(p) or {"timestamp": 100 + len(calls)}):
            sent = self.sig.send("a" * 150, ME, quote={"ts": 7, "who": "carol", "text": "q"})
            self.sig.react("❤️", "carol", 7, ME)
        self.assertEqual(calls[0]["quoteAuthor"], "+41790000002")       # carol's number
        self.assertNotIn("quoteAuthor", calls[1])
        self.assertEqual([ts for ts, _ in sent], [101, 102])
        self.assertEqual(calls[2], {"recipient": [ME], "emoji": "❤️", "targetAuthor": "+41790000002",
                                    "targetTimestamp": 7})
        with self.assertRaises(RuntimeError):
            self.sig.address("__proto__")

    def test_unknown_methods_and_parameters(self):
        for method in ("updateContact", "sendContacts", "joinGroup", "block", "sendReaction", "remoteDelete",
                       "sendMessageRequestResponse", "__proto__", "", None, ["send"]):
            self.refused(method, {})
        self.refused("send", {"recipient": [ME], "message": "x", "username": ["evil.01"]})
        self.refused("send", {"recipient": [ME], "message": "x", "noteToSelf": True})
        self.refused("updateGroup", {"groupId": GID, "member": [self.STRANGER]})
        self.refused("send", "not a dict")

    def test_recipients(self):
        self.passes("send", {"recipient": [ME], "message": "x"})
        self.passes("sendTyping", {"recipient": [ME]})
        for rcpt in ([self.STRANGER], [ME, self.STRANGER], [], "+41790000777", [5], None):
            self.refused("send", {"recipient": rcpt, "message": "x"})
        self.refused("send", {"message": "x"})                                     # no recipient at all
        self.refused("getAttachment", {"id": "a", "recipient": self.STRANGER})

    def test_groups(self):
        self.refused("send", {"groupId": GID, "message": "x"})
        self.refused("sendStory", {"attachment": "/f", "groupId": GID})
        self.refused("updateGroup", {"groupId": GID})
        self.refused("send", {"groupId": GID, "recipient": [ME], "message": "x"})
        self.passes("quitGroup", {"groupId": GID, "delete": True})                  # leaving is always allowed
        self.passes("listGroups", {"detailed": True, "groupId": [GID]})
        self.sig.trusted_groups.add(GID)
        self.passes("send", {"groupId": GID, "message": "x"})
        self.passes("updateGroup", {"groupId": GID})

    def test_my_story_needs_owner_only_contacts(self):
        contacts = [{"uuid": ME}, {"uuid": CAROL}]
        real_call = self.sig._call

        def fake_call(method, params, timeout=60):
            if method == "listContacts":
                return contacts
            return real_call(method, params, timeout)

        self.sig._call = fake_call
        self.passes("sendStory", {"attachment": "/f"})
        contacts.append({"uuid": self.STRANGER})
        with self.assertRaisesRegex(RuntimeError, "not posted: my contacts include"):
            self.sig.post_story(Path("/f"))
        contacts[-1]["isBlocked"] = True
        self.passes("sendStory", {"attachment": "/f"})


class BlockStrangers(OnlyOwnersCanBeContacted):
    def test_block_only_strangers(self):
        self.passes("block", {"recipient": [self.STRANGER]})
        self.passes("block", {"recipient": ["+41790000777"]})
        for who in ([ME], [ME.upper()], ["+41790000002"], [KENZO], [self.STRANGER, ME], [self.STRANGER] * 2, [],
                    "x", [5], ["not-an-id"], None):
            self.refused("block", {"recipient": who})
        self.refused("block", {"groupId": GID})
        self.refused("block", {"recipient": [self.STRANGER], "groupId": GID})

    def test_unblock_only_owners(self):
        self.passes("unblock", {"recipient": [ME]})
        self.refused("unblock", {"recipient": [self.STRANGER]})

    def test_unblock_owners(self):
        calls = []

        def fake(method, params, timeout=60):
            calls.append((method, params))
            if method == "listContacts":
                return [{"uuid": ME, "isBlocked": True}, {"uuid": CAROL, "isBlocked": False},
                        {"uuid": self.STRANGER, "isBlocked": True}, "junk"]
            return {}

        self.sig._call = fake
        self.assertEqual(self.sig.unblock_owners(), [ME])
        self.assertEqual(calls[1:], [("unblock", {"recipient": [ME]})])

    def test_who_is_a_stranger(self):
        me = {KENZO}
        self.assertTrue(agent.stranger_id(self.STRANGER, OWNERS, me))
        self.assertTrue(agent.stranger_id(self.STRANGER.upper(), OWNERS, me))
        for ident in (ME, ME.upper(), CAROL, "+41790000002", KENZO, "", None, 5, "../x", "+1"):
            self.assertFalse(agent.stranger_id(ident, OWNERS, me), ident)
        self.assertEqual(agent.sender_of(dm(self.STRANGER)), self.STRANGER)
        self.assertIsNone(agent.sender_of(gmsg(self.STRANGER)))                     # groups: handled by GroupGuard
        for junk in (None, {}, {"envelope": {"sourceUuid": self.STRANGER}}, {"envelope": {"dataMessage": "x"}}):
            self.assertIsNone(agent.sender_of(junk))


class ExplicitRecipients(unittest.TestCase):
    MULTI = {"owners": {"alice": {"uuid": ME}, "carol": {"uuid": CAROL}}}
    SINGLE = {"owners": {"owner": {"number": "+41790000001"}}}

    def test_pick_owner(self):
        with self.assertRaisesRegex(agent.ConfigError, "several owners.*--to alice\\|carol"):
            agent.pick_owner(self.MULTI, "", "k")
        self.assertEqual(agent.pick_owner(self.MULTI, "carol", "k"), "carol")
        for bad in ("bob", "../x", "__proto__", "owner"):
            with self.assertRaises(agent.ConfigError):
                agent.pick_owner(self.MULTI, bad, "k")
        self.assertEqual(agent.pick_owner(self.SINGLE, "", "p"), "owner")
        with self.assertRaises(agent.ConfigError):
            agent.pick_owner(self.SINGLE, "alice", "p")

    def test_groups_on_the_command_line(self):
        on = {**self.MULTI, "groups": {"enabled": True}}
        self.assertEqual(agent.pick_owner(on, "group:Famiglia", "k", groups=True), "group:Famiglia")
        for cfg, to, groups in ((on, "group:Famiglia", False),                  # once: no Signal, no groups
                                ({**self.MULTI, "groups": {"enabled": False}}, "group:F", True),
                                (on, "group:", True), (on, "group:a\nb", True)):
            with self.assertRaises(agent.ConfigError, msg=(to, groups)):
                agent.pick_owner(cfg, to, "k", groups=groups)
        self.assertEqual(agent._to_arg({"to": "group:Famiglia"}), "group:Famiglia")
        self.assertIsNone(agent._to_arg({"to": "group:"}))

    def test_group_names_resolve_to_trusted_groups_only(self):
        guard = agent.GroupGuard(None, {}, set(), lambda m: None)
        guard.names = {"G1": "Famiglia", "G2": "Lavoro", "G3": "Lavoro", "G4": "Strangers"}
        guard.revisions = {"G1": 1, "G2": 1, "G3": 1}          # G4: known but not trusted
        self.assertEqual(guard.find(" famíglia "), ("G1", ""))
        self.assertIn("several groups", guard.find("Lavoro")[1])
        self.assertIsNone(guard.find("Strangers")[0])
        self.assertNotIn("Strangers", guard.find("x")[1])       # untrusted groups aren't listed either
        item = {"kind": "schedule", "owner": "group:famiglia"}
        self.assertEqual(agent.route_to_group(item, guard, True), "")
        self.assertEqual(item["group"], "G1")
        self.assertIn("off", agent.route_to_group({"owner": "group:Famiglia"}, guard, False))
        self.assertIn("not in a group", agent.route_to_group({"owner": "group:Nope"}, guard, True))
        self.assertEqual(agent.route_to_group({"owner": "carol"}, guard, True), "")
        self.assertEqual(agent.route_to_group({"owner": "group:x", "group": "G9"}, guard, True), "")   # a group message

    def test_item_owner_has_no_default(self):
        self.assertEqual(agent.item_owner({"kind": "cli_send"}, ["alice", "carol"])[0], None)
        self.assertIn("--to alice|carol", agent.item_owner({"kind": "cli_send"}, ["alice", "carol"])[1])
        self.assertEqual(agent.item_owner({"owner": "carol"}, ["alice", "carol"]), ("carol", ""))
        self.assertEqual(agent.item_owner({"owner": "bob"}, ["alice", "carol"])[0], None)
        self.assertEqual(agent.item_owner({}, ["owner"]), ("owner", ""))

    def test_cli(self):
        err = __import__("io").StringIO()
        with mock.patch("sys.stderr", new=err):
            for argv in (["send"], ["once", "x"], ["send", "-a", "a", "x"], ["send", "x", "y"]):
                with self.assertRaises(SystemExit, msg=argv):
                    agent.main(argv)                       # no subcommand, and the old flags/names are gone
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            conf = write_agent(root)
            (conf / "config.toml").write_text(OWNERS_TOML)
            with mock.patch("sys.stderr", new=err), mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k"}):
                for argv in (["-C", str(root), "send", "x"], ["-C", str(root), "send", "--to", "bob", "x"]):
                    self.assertEqual(agent.main(argv), 2, argv)     # --to is required with several owners
                self.assertIn("--to me|carol", err.getvalue())
                with mock.patch.object(agent, "client", lambda paths, op, text, to: 0 if to == "carol" else 9):
                    self.assertEqual(agent.main(["-C", str(root), "send", "--to", "carol", "hi"]), 0)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(agent, "run") as run, \
                mock.patch.object(agent, "setup_logging"), mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k"}):
            root = Path(d)
            write_agent(root)
            self.assertEqual(agent.main(["-C", str(root), "run"]), 0)
            run.assert_called_once()
            self.assertEqual(run.call_args[0][0].root, root.resolve())


class MessageOwner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        cfg = agent.load_config(write_agent(d, "a"))
        self.tb = agent.Toolbox(d, d / "st")
        self.sent = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_hidden_without_relay(self):
        names = {sp["function"]["name"] for sp in self.tb.specs()}
        self.assertNotIn("message_owner", names)
        self.assertTrue(self.tb.call("message_owner", {"to": "carol", "text": "hi"}).startswith("error"))

    def test_validation(self):
        def relay(to, text):
            if to != "carol":
                raise RuntimeError(f"unknown owner {to!r}")
            self.sent.append((to, text))
            return "delivered to carol"
        self.tb.relay = relay
        self.assertIn("message_owner", {sp["function"]["name"] for sp in self.tb.specs()})
        self.assertEqual(self.tb.call("message_owner", {"to": "carol", "text": "  papà ti viene a prendere  "}),
                         "delivered to carol")
        self.assertEqual(self.sent, [("carol", "papà ti viene a prendere")])
        for args in ({"to": "carol"}, {"to": "carol", "text": "  "}, {"to": 5, "text": "x"}, {"to": "carol", "text": ["x"]},
                     {"to": "carol", "text": "x" * 2001}, {"to": "bob", "text": "x"}):
            self.assertTrue(self.tb.call("message_owner", args).startswith("error"), args)
        self.assertEqual(len(self.sent), 1)


class SignalProxy(unittest.TestCase):
    def test_java_proxy_args(self):
        self.assertEqual(agent.java_proxy_args({"HTTPS_PROXY": "http://127.0.0.1:3128"}),
                         ["-Dhttps.proxyHost=127.0.0.1", "-Dhttps.proxyPort=3128",
                          "-Dhttp.proxyHost=127.0.0.1", "-Dhttp.proxyPort=3128"])
        self.assertEqual(agent.java_proxy_args({"https_proxy": "http://[::1]:8080/"})[0], "-Dhttps.proxyHost=[::1]")
        self.assertEqual(agent.java_proxy_args({}), [])
        for bad in ("socks5://h:1", "http://u:p@h:1", "http://h", "http://h:0", "http://h:99999",
                    "http://h:1 -Dx=y", "http://h:1\n", HOSTILE):
            self.assertEqual(agent.java_proxy_args({"HTTPS_PROXY": bad}), [], bad)

    def test_signal_argv(self):
        cfg = {"signal": {"cli": "signal-cli", "config_dir": "", "account": "+41790000009", "max_chunk": 100},
               "owners": {"owner": {"number": "+41790000001", "uuid": ""}}}
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:3128"}):
            argv = agent.Signal(cfg, None, Path("log")).argv
        self.assertEqual(argv[0], "signal-cli")
        self.assertEqual(argv[1:3], ["-Dhttps.proxyHost=127.0.0.1", "-Dhttps.proxyPort=3128"])
        self.assertEqual(argv[-3:], ["-a", "+41790000009", "jsonRpc"])
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(agent.Signal(cfg, None, Path("log")).argv, ["signal-cli", "-a", "+41790000009", "jsonRpc"])

    def test_missing_signal_cli_is_retried(self):
        cfg = {"signal": {"cli": "/nonexistent/signal-cli", "config_dir": "", "account": "+41790000009",
                          "max_chunk": 100}, "owners": {"owner": {"number": "+41790000001", "uuid": ""}}}
        with tempfile.TemporaryDirectory() as d:
            sig = agent.Signal(cfg, None, Path(d) / "signal-cli.log")
            with mock.patch.object(agent.time, "sleep", side_effect=[None, KeyboardInterrupt]), \
                    self.assertLogs("agent", "ERROR") as logs, self.assertRaises(KeyboardInterrupt):
                sig._supervise()
        self.assertEqual(len(logs.records), 2)
        self.assertIn("could not start signal-cli", logs.output[0])


class Polls(unittest.TestCase):
    me = {KENZO}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.cfg = agent.load_config(write_agent(d, "a"))
        (d / "st").mkdir()
        self.tb = agent.Toolbox(d, d / "st")
        self.a = make_agent(self.cfg, StubLLM([]), agent.Session(d / "st" / "s.json"), self.tb, d / "config")
        self.ch = self.Chan()
        self.tb.channel, self.tb.owner_id = self.ch, "me"

    def tearDown(self):
        self.tmp.cleanup()

    class Chan(FakeSignal):
        def __init__(self):
            super().__init__({})
            self.polls, self.votes, self.ended = [], [], []

        def poll(self, question, options, multi):
            self.polls.append((question, options, multi))
            return 500 + len(self.polls)

        def vote(self, who, ts, indexes, count):
            self.votes.append((who, ts, indexes, count))

        def end_poll(self, ts):
            self.ended.append(ts)

    def test_parse_polls_votes_and_ends(self):
        e = dm(ME, None)
        e["envelope"].update(timestamp=77)
        e["envelope"]["dataMessage"] = {"pollCreate": {"question": "Dinner " + HOSTILE, "allowMultiple": False,
                                                       "options": ["Pizza", "Pasta\nfresca", 3]}}
        oid, m = agent.match_owner(e, OWNERS, self.me, False)
        self.assertEqual(agent.item_kind(m, "owner"), "owner")
        self.assertEqual(m["poll"]["options"], ["Pizza", "Pasta fresca", "?"])      # order and count kept
        self.assertTrue(m["text"].startswith("[poll (one choice): Dinner"))
        self.assertNotIn("\x1b", m["text"])
        e["envelope"]["dataMessage"] = {"pollVote": {"authorUuid": KENZO, "targetSentTimestamp": 42,
                                                     "optionIndexes": [1, 0, 1, 99, -1, "x"], "voteCount": 2}}
        m = agent.match_owner(e, OWNERS, self.me, False)[1]
        self.assertEqual((agent.item_kind(m, "owner"), m["poll_target"], m["poll_author"], m["vote"]),
                         ("poll", 42, agent.AGENT, [0, 1]))
        e["envelope"]["dataMessage"] = {"pollTerminate": {"targetSentTimestamp": 42}}
        self.assertTrue(agent.match_owner(e, OWNERS, self.me, False)[1]["poll_end"])
        g = gmsg(CAROL, None, pollVote={"authorUuid": ME, "targetSentTimestamp": 9, "optionIndexes": []})
        p = agent.group_message(g, OWNERS, self.me, ["Kenzo"])
        self.assertEqual((p["poll_author"], p["vote"], p["addressed"]), ("me", [], False))
        g = gmsg(CAROL, None, pollCreate={"question": "Kenzo, pizza?", "options": ["yes", "no"]})
        self.assertTrue(agent.group_message(g, OWNERS, self.me, ["Kenzo"])["addressed"])   # names it
        stranger = gmsg("cccccccc-1111-2222-3333-444444444444", None, pollCreate={"question": "q", "options": ["a", "b"]})
        self.assertIsNone(agent.group_message(stranger, OWNERS, self.me, ["Kenzo"]))
        e["envelope"]["dataMessage"] = {"pollCreate": {"question": "q", "options": ["only one"]}}
        self.assertIsNone(agent.match_owner(e, OWNERS, self.me, False)[1])         # not a valid poll, no text

    def test_create_vote_end_and_context_lines(self):
        tb, s = self.tb, self.a.session
        for bad in ({"options": ["a", "b"]}, {"question": "q", "options": ["a"]}, {"question": "q", "options": "ab"},
                    {"question": "q", "options": ["a", "A"]}, {"question": "q", "options": ["a", "x" * 101]},
                    {"question": "q", "options": [str(i) for i in range(11)]}, {"question": "x" * 201, "options": ["a", "b"]},
                    {"question": "q\x1b", "options": ["a", "b"]}, {"question": "q", "options": ["a", 3]},
                    {"question": "q", "options": ["a", "b"], "multi": "no"}):
            self.assertTrue(tb.call("create_poll", bad).startswith("error"), bad)
        self.assertEqual(self.ch.polls, [])
        self.assertEqual(tb.call("create_poll", {"question": "Dinner?", "options": ["Pizza", " Pasta "]}),
                         "poll sent: Dinner?")
        self.assertEqual(self.ch.polls, [("Dinner?", ["Pizza", "Pasta"], True)])
        self.assertEqual(agent.Session(s.path).refs[-1]["poll"]["options"], ["Pizza", "Pasta"])   # saved
        # votes from owners become context lines, no LLM call
        for item in ({"vote": [1]}, {"vote": []}, {"vote": [0, 1], "poll_target": 1}, {"poll_end": True}):
            agent._handle({"kind": "poll", "owner": "carol", "text": "", "poll_target": 501,
                           "poll_author": agent.AGENT, **item}, self.a, self.ch)
        self.assertEqual([b.split("] ", 1)[1] for b in s.backlog], [
            '[carol] voted "Pasta" in your poll: Dinner?', "[carol] withdrew their vote in your poll: Dinner?",
            '[carol] voted option 1, option 2 in your poll (an earlier one)', "[carol] ended their poll (an earlier one)"])
        # the agent votes on an owner's poll and ends its own
        s.add_ref(600, "me", "[poll …]", agent.poll_info({"question": "Città trip?", "options": ["Rome", "Milan"],
                                                           "allowMultiple": False}))
        self.assertIn("one answer", tb.vote_poll(["1", "Milan"]))
        self.assertEqual(tb.vote_poll(["milan"], "citta"), "voted Milan in: Città trip?")
        self.assertEqual(tb.vote_poll([1]), "voted Rome in: Città trip?")
        self.assertEqual(tb.vote_poll([]), "vote withdrawn in: Città trip?")
        self.assertEqual(self.ch.votes, [("me", 600, [1], 1), ("me", 600, [0], 2), ("me", 600, [], 3)])
        self.assertIn("no answer 'Paris'", tb.vote_poll(["Paris"]))
        self.assertIn("no recent poll has that", tb.vote_poll(["Rome"], "dinner"))   # its own poll isn't votable
        self.assertEqual(tb.end_poll("dinner"), "ended the poll: Dinner?")
        self.assertIn("no recent poll has that", tb.end_poll("citta"))               # owners' polls: not ours to end
        self.assertEqual(self.ch.ended, [501])

    def test_bad_polls_in_session_json_are_normalised(self):
        path = Path(self.tmp.name) / "old.json"
        path.write_text(json.dumps({"refs": [
            {"ts": 1, "who": "me", "text": "a", "poll": {"q": "Q", "options": ["x"] * 50, "mine": -3}},
            {"ts": 2, "who": "me", "text": "b", "poll": {"q": 5, "options": ["x", "y"]}},
            {"ts": 3, "who": "me", "text": "c", "poll": "nope"}]}))
        refs = agent.Session(path).refs
        self.assertEqual((len(refs[0]["poll"]["options"]), refs[0]["poll"]["mine"]), (10, 0))
        self.assertEqual([("poll" in r) for r in refs], [True, False, False])

    def test_tools_and_prompt_need_a_channel(self):
        plain = agent.Toolbox(Path(self.tmp.name), Path(self.tmp.name) / "st")
        self.assertFalse({"create_poll", "vote_poll", "end_poll"} & {s["function"]["name"] for s in plain.specs()})
        self.assertIn("error", plain.create_poll("q", ["a", "b"]))
        self.assertIn("# Polls", self.a.system_prompt())


class ReactionsAndQuotes(unittest.TestCase):
    me = {KENZO}

    def test_parse_reactions_and_quotes(self):
        r = agent.owner_message(dm(ME, None) | {}, OWNERS["me"], self.me, False, "me")
        self.assertIsNone(r)
        e = dm(ME)
        e["envelope"]["dataMessage"] = {"reaction": {"emoji": "👍", "targetAuthorUuid": KENZO,
                                                     "targetSentTimestamp": 42, "isRemove": False}}
        self.assertEqual(agent.match_owner(e, OWNERS, self.me, False),
                         ("me", {"text": "", "attachments": [], "reaction": "👍", "target": 42}))
        self.assertEqual(agent.item_kind(agent.match_owner(e, OWNERS, self.me, False)[1], "owner"), "reaction")
        e["envelope"]["dataMessage"]["reaction"]["isRemove"] = True
        self.assertIsNone(agent.match_owner(e, OWNERS, self.me)[1])
        e["envelope"]["dataMessage"]["reaction"].update(isRemove=False, targetAuthorUuid=ME)   # to their own message
        self.assertIsNone(agent.match_owner(e, OWNERS, self.me)[1])
        e = dm(ME, "yes")
        e["envelope"].update(timestamp=99)
        e["envelope"]["dataMessage"]["quote"] = {"id": 42, "authorUuid": KENZO, "text": "Shall I " + HOSTILE}
        m = agent.match_owner(e, OWNERS, self.me, False)[1]
        self.assertEqual((m["ts"], m["quote"]["ts"], m["quote"]["who"]), (99, 42, agent.AGENT))
        self.assertNotIn("\x1b", m["quote"]["text"])
        g = gmsg(CAROL, "sure", quote={"id": 3, "authorUuid": ME, "text": "x" * 1000})
        g["envelope"]["timestamp"] = 7
        p = agent.group_message(g, OWNERS, self.me, ["Kenzo"])
        self.assertEqual((p["quote"]["who"], len(p["quote"]["text"]), p["ts"]), ("me", 300, 7))
        g = gmsg(CAROL, None, reaction={"emoji": "😂", "targetAuthorUuid": KENZO, "targetSentTimestamp": 5})
        self.assertEqual(agent.group_message(g, OWNERS, self.me, ["Kenzo"])["reaction"], "😂")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.cfg = agent.load_config(write_agent(d, "a"))
        self.tb = agent.Toolbox(d, d / "st")
        (d / "st").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def agent(self, replies):
        return make_agent(self.cfg, StubLLM(replies), agent.Session(Path(self.tmp.name) / "st" / "s.json"),
                           self.tb, Path(self.tmp.name) / "config")

    class Chan(FakeSignal):
        def __init__(self):
            super().__init__({})
            self.reacted, self.quotes, self.n = [], [], 1000

        def send(self, text, quote=None):
            self.sent.append(text)
            self.quotes.append(quote)
            self.n += 1
            return [(self.n, text)]

        def react(self, emoji, who, ts):
            self.reacted.append((emoji, who, ts))

    def test_tools_hidden_without_a_channel(self):
        names = {s["function"]["name"] for s in self.tb.specs()}
        self.assertFalse(names & {"react", "quote_reply"})
        self.assertIn("error", self.tb.react("👍"))

    def test_turn_reacts_quotes_and_remembers_what_was_sent(self):
        react = {"id": "1", "type": "function", "function": {"name": "react",
                                                               "arguments": '{"emoji": "👍", "message": "citta"}'}}
        quote = {"id": "2", "type": "function", "function": {"name": "quote_reply", "arguments": "{}"}}
        a = self.agent([{"tool_calls": [react, quote]}, {"content": "done"}])
        ch = self.Chan()
        self.tb.channel = ch
        self.tb.owner_id = "me"
        a.session.add_ref(10, agent.AGENT, "Città trip?")
        agent._handle({"kind": "owner", "owner": "me", "text": "Città is lovely", "ts": 50,
                       "quote": {"ts": 1, "who": "me", "text": HOSTILE}}, a, ch)
        self.assertEqual(ch.reacted, [("👍", "me", 50)])       # the owner's message, not the agent's own
        self.assertEqual(ch.quotes[-1]["ts"], 50)
        self.assertEqual(a.session.refs[-1], {"ts": 1001, "who": agent.AGENT, "text": "done"})
        self.assertIn("[replying to their own message: " + HOSTILE, a.llm.calls[0][-1]["content"])
        self.assertIn("react", a.system_prompt())
        agent._handle({"kind": "reaction", "owner": "me", "text": "", "reaction": "❤️", "target": 1001}, a, ch)
        agent._handle({"kind": "reaction", "owner": "me", "text": "", "reaction": "😮", "target": 5}, a, ch)
        self.assertIn("reacted ❤️ to your message: done", a.session.backlog[0])
        self.assertIn("an earlier message of yours", a.session.backlog[1])
        self.assertEqual(len(ch.sent), 1)                        # reactions get no reply
        self.assertEqual(agent.Session(a.session.path).refs, a.session.refs)   # survives a restart

    def test_react_validation(self):
        self.tb.channel = self.Chan()
        a = self.agent([])
        self.assertIn("no recent message", self.tb.react("👍"))
        a.session.add_ref(5, agent.AGENT, "agent text")       # the agent's own messages are not targets
        self.assertIn("no recent message", self.tb.quote_reply())
        a.session.add_ref(6, "carol", "hello there")
        for bad in ("", "ok", "👍 ok", "x" * 20, 5, "\x1b[31m"):
            self.assertIn("error", self.tb.react(bad))
        self.assertIn("no recent message contains", self.tb.react("👍", "nope"))
        self.assertIn("error", self.tb.react("👍", ["x"]))
        self.assertTrue(self.tb.react("1️⃣", "HELLO").startswith("reacted"))

    def test_command_with_a_quote_is_still_a_command(self):
        a = self.agent([])
        ch = self.Chan()
        agent._handle({"kind": "owner", "owner": "me", "text": "/help", "quote": {"ts": 1, "who": "me",
                                                                                "text": "x"}}, a, ch)
        self.assertIn("/reset clears the conversation", ch.sent[0])


class Harness(unittest.TestCase):
    """opencode as the harness: its lockdown config, the bridge the plugin reaches, and the HTTP client."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "g", "OPENROUTER_API_KEY": "o"}):
            self.cfg = agent.load_config(write_agent(self.d, "a"))
        self.tb = agent.Toolbox(self.d, self.d / "st")
        (self.d / "st").mkdir()
        self.a = make_agent(self.cfg, StubLLM([]), agent.Session(self.d / "st" / "s.json"), self.tb,
                            self.d / "config")
        self.a.session.oc = "ses_mine"

    def tearDown(self):
        self.tmp.cleanup()

    def test_config_adds_only_the_bridge_parts(self):
        c = agent.opencode_config(self.cfg)
        self.assertEqual(set(c), {"default_agent", "agents", "plugins"})   # the rest is the agent's opencode config
        self.assertEqual(c["plugins"], [str(agent.PLUGIN_DIR)])
        self.assertEqual(c["agents"][c["default_agent"]]["system"], agent.OC_SYSTEM)
        rules = agent.session_rules(["send_file", "react"])
        self.assertEqual({r["action"] for r in rules if r["effect"] == "deny"},
                         set(agent.Toolbox.TABLE) - {"send_file", "react"} | {"automation*"})

    def test_opencode_env_is_the_users_plus_the_bridge(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "g", "HTTPS_PROXY": "http://p:1",
                                          "OPENCODE_CONFIG": "/x", "M1_BRIDGE_TOKEN": "old"}):
            oc = agent.Opencode(self.cfg, self.d / "oc", self.d / "b.sock", "tok")
        env = oc.env
        self.assertEqual((env["GEMINI_API_KEY"], env["HTTPS_PROXY"]), ("g", "http://p:1"))   # as the TUI gets it
        self.assertNotIn("OPENCODE_CONFIG", env)                       # nothing of the bridge's own environment
        self.assertEqual(env["HOME"], str(self.d / "oc"))              # opencode's data in state/
        self.assertEqual({env[f"XDG_{k}_HOME"] for k in ("DATA", "STATE", "CACHE")}, {str(self.d)})   # .../oc itself
        self.assertEqual(env["OPENCODE_CONFIG_DIR"], str(self.d / "config" / "opencode"))
        self.assertEqual(env["M1_BRIDGE_TOKEN"], "tok")
        self.assertEqual((env["OPENCODE_DISABLE_PROJECT_CONFIG"], env["OPENCODE_DISABLE_CLAUDE_CODE"]), ("1", "1"))
        self.assertTrue(env["PATH"].startswith(os.path.dirname(sys.executable) + os.pathsep))
        self.assertEqual(json.loads(env["OPENCODE_CONFIG_CONTENT"]), agent.opencode_config(self.cfg))
        self.assertGreaterEqual(len(oc.password), 32)

    def test_agent_face_for_the_skills(self):
        conf = self.d / "config"
        env = lambda: agent.Opencode(self.cfg, self.d / "oc", self.d / "b.sock", "t").env
        self.assertNotIn("AGENT_AVATAR", env())
        (conf / "avatar.jpg").write_bytes(JPG)
        self.assertEqual(env()["AGENT_AVATAR"], str(conf / "avatar.jpg"))
        (conf / "avatar-template.png").write_bytes(b"\x89PNG\r\n\x1a\nface")    # the face close-up wins
        self.assertEqual(env()["AGENT_AVATAR"], str(conf / "avatar-template.png"))

    def test_wait_approves_permission_prompts_once(self):
        seen, waits = [], [0]

        def handler(req):
            seen.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
            if req.url.path.endswith("/wait"):
                waits[0] += 1
                if waits[0] == 1:
                    raise httpx.ReadTimeout("still running")
                return httpx.Response(204)
            if req.url.path.endswith("/permission"):
                return httpx.Response(200, json={"data": [{"id": "per_1", "action": "bash", "resources": ["ls"]},
                                                          {"id": "../x"}, "junk"]})
            return httpx.Response(204)
        oc = self.fake(handler)
        oc.wait("ses_mine")
        replies = [(p, b) for m, p, b in seen if p.endswith("/reply")]
        self.assertEqual(replies, [("/api/session/ses_mine/permission/per_1/reply", {"decision": "once"})])

    def ask(self, bridge, **req):
        return bridge.handle(json.dumps(req).encode())

    def test_bridge_refuses_anything_but_the_running_turn(self):
        b = agent.Bridge("tok")
        good = {"token": "tok", "session": "ses_mine"}
        self.assertFalse(self.ask(b, op="context", **good)["ok"])            # no turn running
        b.agent = self.a
        self.assertTrue(self.ask(b, op="context", **good)["ok"])
        for bad in ({"op": "context", "token": "nope", "session": "ses_mine"},
                    {"op": "context", "token": 5, "session": "ses_mine"},
                    {"op": "context", "token": "tök", "session": "ses_mine"},
                    {"op": "context", "session": "ses_mine"},
                    {"op": "context", "token": "tok", "session": "ses_other"},
                    {"op": "context", "token": "tok", "session": ["ses_mine"]},
                    {"op": "__proto__", **good}, {"op": ["tool"], **good}, {"op": "send", **good}):
            self.assertFalse(self.ask(b, **bad)["ok"], bad)
        self.assertFalse(b.handle(b"{not json")["ok"])
        self.assertFalse(b.handle(b"\xff")["ok"])
        r = self.ask(b, op="tool", name="message_owner", args={"to": "x", "text": "y"}, **good)   # not offered here
        self.assertTrue(r["result"].startswith("error: unknown tool"))
        for name in ("__init__", "call", None, 5, HOSTILE):
            self.assertTrue(self.ask(b, op="tool", name=name, args={}, **good)["result"].startswith("error"), name)
        self.assertTrue(self.ask(b, op="tool", name="send_file", args=[1], **good)["result"].startswith("error"))
        self.assertTrue(self.ask(b, op="tool", name="send_file", args={"path": HOSTILE},
                                 **good)["result"].startswith("error"))

    def test_bridge_serves_a_client_session_of_a_conversation(self):
        b = agent.Bridge("tok")
        self.assertFalse(self.ask(b, op="context", token="tok", session="ses_web")["ok"])   # nothing to serve yet
        b.default, b.sessions["ses_web"] = self.a, self.a
        self.assertTrue(self.ask(b, op="context", token="tok", session="ses_web")["ok"])   # the web UI in its session
        self.assertTrue(self.ask(b, op="context", token="tok", session="ses_new")["ok"])   # a new session: admin's chat
        r = self.ask(b, op="tool", token="tok", session="ses_web", name="send_file", args={"path": HOSTILE})
        self.assertTrue(r["ok"] and r["result"].startswith("error"))    # runs on that conversation, with its checks

    def test_opencode_listens_on_the_configured_port(self):
        self.cfg["opencode"]["port"] = 4096      # pithos --publish relays to the same port inside the sandbox
        with mock.patch.object(agent.subprocess, "Popen") as popen, \
                mock.patch.object(agent.Opencode, "_server_url", return_value="http://127.0.0.1:4096"), \
                mock.patch.object(agent.Opencode, "_copy_output"), mock.patch.object(agent.Opencode, "call"):
            popen.return_value.poll.return_value = None
            agent.Opencode(self.cfg, self.d / "oc", self.d / "b.sock", "t").start()
        self.assertEqual(popen.call_args[0][0][-4:], ["--hostname", "127.0.0.1", "--port", "4096"])

    def fake(self, handler):
        oc = agent.Opencode(self.cfg, self.d / "oc", self.d / "b.sock", "tok")
        oc.proc = mock.Mock(poll=mock.Mock(return_value=None))
        oc.http = httpx.Client(base_url="http://oc", transport=httpx.MockTransport(handler))
        oc.bridge = agent.Bridge("tok")
        return oc

    def test_turn_returns_the_answer_after_the_message(self):
        seen = []
        history = [{"type": "idle"},
                   {"type": "assistant", "content": [{"type": "text", "text": "second"}], "cost": 0.002,
                    "tokens": {"input": 10, "output": 2}},
                   {"type": "assistant", "content": [{"type": "tool", "name": "send_file"},
                                                     {"type": "text", "text": "first "}], "cost": 0.001},
                   {"type": "user", "text": "hi"},
                   {"type": "assistant", "content": [{"type": "text", "text": "an older answer"}]}]

        def handler(req):
            seen.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
            if req.url.path.endswith("/message"):
                return httpx.Response(200, json={"data": history})
            if req.url.path.endswith("/prompt"):
                return httpx.Response(200, json={"data": {"id": "msg_1"}})
            return httpx.Response(204)
        oc = self.fake(handler)
        self.assertEqual(oc.turn(self.a, "hi", [{"uri": "data:x"}]), "first second")
        self.assertEqual(seen[0][:2], ("PATCH", "/api/session/ses_mine"))     # permissions for its tools
        self.assertEqual(seen[0][2]["permissions"], agent.session_rules(self.a.tool_names(), self.a.toolbox.root))
        self.assertEqual(seen[1][2], {"text": "hi", "files": [{"uri": "data:x"}]})
        self.assertIsNone(oc.bridge.agent)                                    # only during the turn
        oc.turn(self.a, "again")
        self.assertNotIn("PATCH", [m for m, _, _ in seen[3:]])               # rules unchanged: not sent again

    def test_a_moved_conversation_folder_starts_a_new_session(self):
        state, prompts = {"moved": True}, []

        def handler(req):
            if req.url.path.endswith("/prompt"):
                prompts.append(json.loads(req.content))
                if len(prompts) == 1:
                    return httpx.Response(404, json={"_tag": "LocationNotFoundError",
                                                     "location": {"directory": "/gone"}, "message": "gone"})
                return httpx.Response(200, json={"data": {"id": "msg_2"}})
            if req.url.path == "/api/session" and req.method == "POST":
                return httpx.Response(200, json={"data": {"id": "ses_new2"}})
            if req.url.path.endswith("/message"):
                return httpx.Response(200, json={"data": [{"type": "assistant",
                                                           "content": [{"type": "text", "text": "ok"}]},
                                                          {"type": "user"}]})
            return httpx.Response(204)
        oc = self.fake(handler)
        self.assertEqual(oc.turn(self.a, "hi"), "ok")                        # retried in a new session
        self.assertEqual(agent.Session(self.a.session.path).oc, "ses_new2")
        self.assertEqual(prompts, [{"text": "hi"}, {"text": "hi"}])
        self.a.session.oc, state["moved"] = "ses_mine", False
        oc.rules.clear()

        def other_404(req):                                                  # any other 404 is not a moved folder
            if req.url.path.endswith("/prompt"):
                return httpx.Response(404, json={"_tag": "SomethingElse"})
            return httpx.Response(204)
        oc = self.fake(other_404)
        with self.assertRaises(agent.OpencodeError):
            oc.turn(self.a, "hi")
        self.assertEqual(self.a.session.oc, "ses_mine")

    def test_errors_lost_sessions_and_rejected_files(self):
        state = {"lost": True, "error": True}
        calls = []

        def handler(req):
            calls.append((req.method, req.url.path))
            if req.method == "PATCH" and state["lost"]:
                return httpx.Response(404, json={"_tag": "SessionNotFoundError"})
            if req.url.path == "/api/session":
                return httpx.Response(200, json={"data": {"id": "ses_new1"}})
            if req.url.path.endswith("/prompt"):
                return httpx.Response(200, json={"data": {"id": "msg_9"}})
            if req.url.path.endswith("/message"):
                step = {"type": "assistant", "content": [], "error": {"message": HOSTILE}} if state["error"] \
                    else {"type": "assistant", "content": [{"type": "text", "text": "ok"}]}
                return httpx.Response(200, json={"data": [step, {"type": "user"}]})
            if req.url.path.endswith("/revert/stage"):
                return httpx.Response(500, text="nope")
            return httpx.Response(204)
        oc = self.fake(handler)
        with self.assertRaises(agent.ModelError) as cm:
            oc.turn(self.a, "hi")
        self.assertEqual(cm.exception.message_id, "msg_9")
        self.assertEqual(agent.Session(self.a.session.path).oc, "ses_new1")    # lost session replaced and saved
        oc.drop(self.a, "msg_9")                                                # can't revert: start over
        self.assertEqual(self.a.session.oc, "")
        state.update(lost=False, error=False)
        self.assertEqual(oc.turn(self.a, "hi"), "ok")
        for bad in ({"id": "../../x"}, {"id": 5}, None):
            self.a.session.oc = ""
            oc.call = lambda *a, bad=bad, **k: bad
            with self.assertRaises(agent.OpencodeError):
                oc.session(self.a)
