import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from policy import instant, local, next_slot, DAY, HOUR
from registry import process, start, transaction
from report import report


def at(hm, day=23):
    return instant(f"2026-12-{day}T{hm}:00+03:00")


def message(mid, when, out, **extra):
    return dict(id=mid, date=local(when).isoformat(), out=out, **extra)


def question(mid=1, priority="P1", **extra):
    return dict(id=mid, chat_id=-10, type="approval", title="Согласование",
                priority=priority, **extra)


def packet(now, priority="P1", **extra):
    return dict(through=local(now).isoformat(), complete=True, checked=[-10], chats=[dict(chat_id=-10, results=[
        message(1, now - 600, False, text="PRIVATE", topic_id=7)])],
        questions=[question(priority=priority, **extra)], events=[])


def add_event(p, kind, when, mid=2, out=True, topic=7, related=True, media=False, **extra):
    p["through"] = local(when).isoformat()
    p["chats"][0]["results"].append(message(mid, when, out, topic_id=topic, media=media))
    p["events"].append(dict(id=mid, chat_id=-10, question_id=1, kind=kind, related=related, **extra))


class Shadow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "reaction-control.sqlite3"
        self.tasks = self.db.with_name("tasks.json")
        self.t = at("12:15")
        start(self.db, at("00:00"), 3)

    def send(self, p, when=None):
        return process(self.db, "observe", when or instant(p["through"]), p)

    def tick(self, *times):
        for t in times:
            process(self.db, "tick", t)

    def rows(self, table="incident"):
        with transaction(self.db) as db:
            return [dict(r) for r in db.execute("SELECT * FROM " + table + " ORDER BY rowid")]

    def row(self):
        return self.rows()[0]

    def times(self):
        return [r["calculated_at"] for r in self.rows("delivery")]

    def owner(self, when, action, key=1, **extra):
        process(self.db, "owner", when, dict(incident=1, action=action, owner_message_id=key, **extra))

    def test_approval_detection_anchor_and_briefs(self):
        self.send(packet(self.t))
        self.assertEqual(self.row()["created_at"], at("12:05"))
        self.assertEqual(self.row()["detected_at"], at("12:15"))
        for t in [at("14:15"), at("16:15"), at("18:30"), at("08:00", 24), at("08:00", 25)]:
            self.assertEqual(self.row()["next_notification"], t)
            self.tick(t-1, t)
        self.assertEqual(self.times(), [at(x) for x in ("12:15", "14:15", "16:15", "18:30")]
                         + [at("08:00", 24), at("08:00", 25)])

    def test_reimport_restart_concurrent_tick_and_no_message_body(self):
        p = packet(self.t)
        self.send(p)
        original = self.row()
        self.send(p, self.t+1800)
        self.assertEqual(self.row(), original)
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(self.tick, [at("19:45")] * 8))
        self.assertEqual(self.times(), [self.t, at("19:45")])
        self.assertEqual(self.row()["next_notification"], at("08:00", 24))
        self.assertNotIn(b"PRIVATE", self.db.read_bytes())
        self.assertEqual(len(self.rows("evidence")), 1)

    def test_bad_packet_rollback_including_watermark(self):
        p = packet(self.t)
        add_event(p, "invalid", self.t)
        with self.assertRaises(ValueError):
            self.send(p)
        for table in ("source", "incident", "evidence", "delivery"):
            self.assertEqual(self.rows(table), [])
        self.assertIsNone(self.rows("run")[0]["through"])

    def test_p0_night_quarter_hours_and_separate_execution(self):
        t = at("22:55")
        p = packet(t, "P0")
        p["questions"][0]["type"] = "incident"
        self.send(p)
        for minutes in (15, 30, 60, 120, 180):
            self.tick(t + minutes*60)
        self.assertEqual(self.times(), [t + m*60 for m in (0, 15, 30, 60, 120, 180)])
        add_event(p, "accepted", t+181*60)
        self.send(p)
        self.assertEqual(self.row()["reaction_status"], "ACKNOWLEDGED")
        self.assertEqual(self.row()["execution_status"], "IN_PROGRESS")
        self.assertEqual(self.row()["next_notification"], t+241*60)
        self.tick(t+241*60)
        self.assertEqual(report(self.db)["deliveries"][-1]["reasons"], ["execution"])

    def test_night_and_overdue_daytime(self):
        self.send(packet(at("21:00")))
        self.tick(at("23:00"), at("07:59", 24), at("08:00", 24))
        self.assertEqual(self.times(), [at("21:00"), at("08:00", 24)])
        self.assertEqual(self.row()["next_notification"], at("08:00", 25))

    def test_night_detection_collapses_slots(self):
        self.send(packet(at("23:15")))
        self.tick(at("03:15", 24), at("07:59", 24), at("08:00", 24))
        self.assertEqual(self.times(), [at("08:00", 24)])

    def test_night_restart_does_not_send_overdue(self):
        self.send(packet(at("17:00")))
        self.tick(at("23:01"), at("07:59", 24))
        self.assertEqual(self.times(), [at("17:00")])

    def test_p2_only_briefs(self):
        self.send(packet(self.t, "P2"))
        self.tick(at("14:15"), at("16:15"), at("18:30"), at("08:00", 24))
        self.assertEqual(self.times(), [at("08:00", 24)])

    def test_snooze_resume_and_dismiss(self):
        self.send(packet(self.t))
        until = local(at("15:00")).isoformat()
        self.owner(self.t+5, "snooze", until=until)
        self.assertEqual(self.row()["reaction_status"], "SNOOZED")
        self.tick(at("14:15"), at("15:00"))
        self.assertEqual(self.row()["reaction_status"], "WAITING")
        self.owner(at("15:15"), "dismiss", key=2)
        self.tick(at("18:30"))
        self.assertEqual(self.times(), [self.t, at("15:00")])
        self.assertIsNone(self.row()["next_notification"])

    def test_weak_evidence_and_unrelated_attachments(self):
        p = packet(self.t)
        for i, args in enumerate([{"out": False}, {"topic": 8}, {"related": False, "media": True},
                                  {"out": None}, {"via_attachment": True}], 2):
            add_event(p, "answer", self.t+i, mid=i, **args)
        add_event(p, "read", self.t+7, 7)
        add_event(p, "unrelated", self.t+8, 8)
        add_event(p, "uncertain", self.t+9, 9)
        self.send(p)
        self.assertEqual(self.row()["reaction_status"], "WAITING")
        self.assertEqual([r["decision"] for r in self.rows("evidence")][1:],
                         ["not_owner", "wrong_topic", "uncertain", "not_owner",
                          "missing_attachment", "read", "unrelated", "uncertain"])

    def test_ack_is_not_answer(self):
        p = packet(self.t)
        self.send(p)
        add_event(p, "ack", self.t+1)
        self.send(p)
        self.assertEqual(self.row()["reaction_status"], "ACKNOWLEDGED")
        self.assertEqual(self.row()["next_notification"], at("14:15"))
        add_event(p, "answer", self.t+2, 3)
        self.send(p)
        self.assertEqual(self.row()["reaction_status"], "ANSWERED")
        self.assertIsNone(self.row()["next_notification"])

    def test_promise_partial_answer_full_attachment_and_replay(self):
        p = packet(self.t)
        add_event(p, "promise", self.t)
        self.send(p)
        self.assertEqual(self.row()["execution_status"], "OPEN")
        self.assertEqual(self.row()["next_notification"], at("18:30"))
        add_event(p, "partial", self.t+1, 3, media=True)
        add_event(p, "answer", self.t+2, 4)
        add_event(p, "proof", self.t+3, 5, media=True)
        self.send(p)
        self.assertEqual(self.row()["execution_status"], "IN_PROGRESS")
        self.assertEqual(self.row()["reaction_status"], "ANSWERED")
        self.assertEqual(self.row()["next_notification"], at("18:30"))
        add_event(p, "proof", self.t+4, 6, media=True, via_attachment=True, full_result=True)
        self.send(p)
        self.assertEqual(self.row()["execution_status"], "DONE")
        self.assertIsNone(self.row()["next_notification"])
        original = self.row()
        self.send(p, self.t+1800)
        self.assertEqual(self.row(), original)

    def test_exact_promise_due_and_overdue(self):
        p = packet(self.t)
        add_event(p, "promise", self.t, deadline=local(at("15:00")).isoformat())
        self.send(p)
        self.tick(at("14:00"), at("15:00"), at("15:30"))
        self.assertEqual([r["reasons"][0] for r in report(self.db)["deliveries"]],
                         ["advance", "due", "overdue"])

    def test_linked_sources_and_brief_share_one_batch(self):
        t = at("16:30")
        p = packet(t)
        p["chats"][0]["results"].append(message(2, t-1, False))
        p["questions"].append(question(2))
        self.send(p)
        other = packet(t, same_as=1)
        other["questions"][0]["chat_id"] = other["chats"][0]["chat_id"] = 20
        self.send(other)
        self.tick(at("18:30"))
        self.assertEqual(len(self.rows("source")), 3)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(report(self.db)["shadow_batches"], 2)
        self.assertEqual(self.times(), [t,t,at("18:30"),at("18:30")])

    def test_tasks_calendar_due_read_only_and_owner_proof(self):
        task = dict(id=5, due="2026-12-24", done=False, createdAt="2026-12-22T00:00:00Z",
                    text="PRIVATE", priority="med")
        self.tasks.write_text(json.dumps([task, {**task, "id": 6, "due": None}]))
        process(self.db, "queue", at("08:00"))
        self.tick(at("08:00"), at("18:30"), at("08:00", 24), at("08:00", 25))
        self.assertEqual([d["reasons"][0] for d in report(self.db)["deliveries"]
                          if d["incident_id"] == 1], ["advance","advance","due","overdue"])
        self.assertEqual(self.rows()[1]["notification_count"], 4)
        self.assertNotIn(b"PRIVATE", self.db.read_bytes())
        task["done"] = True
        content = json.dumps([task])
        self.tasks.write_text(content)
        process(self.db, "queue", at("09:00", 25))
        self.tick(at("09:00", 25))
        self.assertEqual(self.row()["execution_status"], "OPEN")
        self.owner(at("10:00", 25), "confirm")
        self.assertEqual(self.row()["execution_status"], "DONE")
        self.assertEqual(self.tasks.read_text(), content)

    def test_task_link_does_not_duplicate(self):
        self.tasks.write_text(json.dumps([dict(id=11, due=None, done=False,
            priority="high", text="x", createdAt="2026-12-22T00:00:00Z")]))
        self.send(packet(self.t, task_id=11))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.row()["task_id"], 11)
        self.assertEqual(self.row()["execution_status"], "OPEN")

    def test_report_and_usage(self):
        p = packet(self.t)
        self.send(p)
        self.tick(at("14:15"))
        add_event(p, "answer", at("14:03"))
        self.send(p, at("14:45"))
        self.owner(at("15:00"), "missed_reaction")
        self.owner(at("15:01"), "false_wait", key=2)
        self.assertIsNone(report(self.db)["tg_half_token_delta"])
        self.db.with_name("usage.jsonl").write_text("".join(
            json.dumps(dict(sessionId="s",turnId=turn,total=n))+"\n"
            for turn,n in [("a",30),("a",70),("b",120),("other",900)]))
        result = report(self.db, {"baseline":[["s","a"]], "shadow":[["s","b"]]})
        self.assertEqual(result["tg_half_token_delta"]["extra_per_turn"], 20)
        self.assertEqual(result["late_candidates"], [1])
        self.assertEqual(result["reviewed"]["false_wait"], [1])
        self.assertEqual(result["reviewed"]["missed_reaction"], [1])
        self.assertEqual(result["repeats"], 0)
        self.assertEqual(result["deliveries"][-1]["status"], "superseded")

    def test_shadow_expires_and_cannot_restart_implicitly(self):
        self.send(packet(self.t))
        with self.assertRaises(FileExistsError):
            start(self.db, self.t, 2)
        self.assertFalse(process(self.db, "tick", at("00:00")+3*DAY)["active"])
        self.assertEqual(self.times(), [self.t])

    def test_real_cli_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [sys.executable, "-B", str(ROOT/"scheduler.py"), "--data", tmp]
            def run(*args, data=None):
                return subprocess.run(cmd+list(args), input=data, text=True,
                                      capture_output=True, check=True).stdout
            run("start", "--days", "2")
            self.assertEqual(run("tick"), "")
            cursor = json.loads(run("queue"))["through"]
            run("observe", data=json.dumps(packet(cursor)))
            self.assertEqual(json.loads(run("report"))["detected_questions"], 1)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["reaction-control.sqlite3"])

    def test_p0_acceptance_hourly_anchor_and_stale_proof(self):
        p = packet(self.t, "P0")
        self.send(p)
        add_event(p, "ack", at("12:20"))
        self.send(p)
        self.tick(at("12:30"))
        add_event(p, "accepted", at("12:35"), 3)
        self.send(p)
        add_event(p, "accepted", at("13:05"), 4)
        self.send(p)
        self.assertEqual(self.row()["accepted_at"], at("12:35"))
        self.assertEqual(self.row()["next_notification"], at("13:35"))
        self.tick(at("13:35"))
        add_event(p, "partial", at("13:45"), 5)
        self.send(p)
        add_event(p, "proof", at("13:20"), 6, full_result=True)
        p["through"] = local(at("14:00")).isoformat()
        self.send(p)
        self.assertEqual(self.row()["execution_status"], "IN_PROGRESS")
        self.assertEqual(self.row()["next_notification"], at("14:35"))
        self.assertEqual(self.times(), [self.t, at("12:30"), at("13:35")])
        self.assertEqual(self.rows("evidence")[-1]["decision"], "stale")
        self.owner(at("14:01"), "confirm")
        self.assertIsNone(self.row()["next_notification"])

    def test_between_polls_cancels_tentative_p0_repeat(self):
        p = packet(self.t, "P0")
        self.send(p)
        self.tick(at("12:30"))
        self.assertEqual(report(self.db)["deliveries"][-1]["status"], "pending")
        add_event(p, "answer", at("12:25"))
        p["through"] = local(at("12:45")).isoformat()
        self.send(p)
        self.assertEqual(report(self.db)["deliveries"][-1]["status"], "superseded")
        self.assertEqual(self.row()["notification_count"], 1)
        self.assertEqual(self.row()["next_notification"], at("13:25"))

    def test_three_questions_same_message(self):
        p = packet(self.t)
        p["questions"] = [question(part=n) for n in (1, 2, 3)]
        add_event(p, "answer", self.t, part=2)
        self.send(p)
        self.send(p)
        self.assertEqual([r["reaction_status"] for r in self.rows()],
                         ["WAITING", "ANSWERED", "WAITING"])
        self.assertEqual(len(self.rows("source")), 3)
        self.assertEqual(len(self.rows("delivery")), 2)

    def test_late_answer_on_recovery_and_partial_scan(self):
        p = packet(self.t)
        self.send(p)
        add_event(p, "answer", at("13:15"))
        p["complete"] = False
        self.send(p, at("17:00"))
        self.assertEqual(self.times(), [self.t])
        self.assertEqual(self.rows("run")[0]["through"], self.t)
        self.assertIsNone(self.row()["next_notification"])

    def test_night_boundary_and_seven_days_of_mornings(self):
        for hm, first in [("22:59", at("22:59")), ("23:00", at("08:00", 24)),
                          ("07:59", at("08:00")), ("08:00", at("08:00"))]:
            with self.subTest(hm):
                row = dict(priority="P1", detected_at=at(hm), reaction_status="WAITING",
                           execution_status="NOT_REQUIRED")
                self.assertEqual(next_slot(row, at(hm)-1), first)
                if hm == "22:59":
                    self.assertEqual(next_slot(row, first), at("08:00", 24))
                else:
                    self.assertEqual(next_slot(row, first), first+2*HOUR)
                    self.assertEqual(next_slot(row, first+2*HOUR), first+4*HOUR)
                for day in range(1,8):
                    morning = (first if hm == "23:00" else at("08:00")) + DAY*day
                    self.assertEqual(next_slot(row, morning-1), morning)
                    self.assertEqual(next_slot(row, morning), morning+DAY)

    def test_answer_overnight(self):
        p = packet(at("23:00"))
        self.send(p)
        add_event(p, "answer", at("07:59",24))
        self.send(p)
        self.tick(at("08:00",24))
        self.assertEqual(self.times(), [])

    def test_night_promotion_immediate(self):
        p = packet(at("23:00"))
        self.send(p)
        p["questions"][0]["priority"] = "P0"
        self.send(p, at("23:30"))
        self.assertEqual(self.times(), [at("23:30")])
        self.assertEqual(self.row()["next_notification"], at("23:45"))

    def test_brief_groups_nearby_repeats(self):
        for n, t in enumerate([at("16:00"), at("16:55")], 1):
            p = packet(t)
            p["chats"][0]["chat_id"] = p["questions"][0]["chat_id"] = n
            self.send(p)
        self.tick(at("18:00"), at("18:30"), at("18:55"))
        self.assertEqual(self.times(), [at("16:00"), at("16:55"), at("18:30"), at("18:30")])

    def test_overnight_deadline_evening_warning(self):
        p = packet(self.t)
        add_event(p, "promise", self.t, deadline=local(at("02:00", 24)).isoformat())
        self.send(p)
        self.tick(at("18:30"), at("02:00", 24), at("08:00", 24))
        self.assertEqual([r["reasons"][0] for r in report(self.db)["deliveries"]],
                         ["advance", "overdue"])

    def test_bad_tasks_do_not_break_timer(self):
        self.send(packet(self.t, "P0"))
        self.tasks.write_text("invalid")
        self.tick(self.t+900)
        self.assertEqual(self.times(), [self.t,self.t+900])

    def test_skill_example(self):
        example = (ROOT / "SKILL.md").read_text().split("```json\n")[1].split("```")[0]
        self.send(json.loads(example), self.t)
        self.assertEqual(self.row()["reaction_status"], "ACKNOWLEDGED")
        self.assertEqual(self.row()["next_notification"], at("14:15"))

    def test_compare_matches_complete_turns_by_model_and_time(self):
        trace = self.db.parent / "trace"
        trace.mkdir()
        usage = []
        for i, (day, hm, model, total) in enumerate([
                (22, "12:15", "a", 100), (22, "12:45", "b", 200),
                (23, "12:16", "a", 105), (24, "12:16", "a", 115),
                (24, "12:45", "a", 500), (23, "13:15", "a", 400),
                (23, "12:15", "a", 600)]):
            ts = local(at(hm, day)).isoformat()
            usage.append(dict(sessionId="s",turnId=i,ts=ts,source="reminder",model=model,total=total))
            with (trace / f"2026-12-{day}.jsonl").open("a") as f:
                for name in ["actions.requested", "turn.completed"]:
                    if i == 6 and name == "turn.completed":
                        continue
                    print(json.dumps(dict(name=name,session="s",turn=i,source="http",data=["r-test"])),file=f)
        self.db.with_name("usage.jsonl").write_text("\n".join(map(json.dumps, usage)))
        args = ["r-test", local(at("10:00",22)).isoformat()]
        stats = report(self.db, compare=args)["tg_half_token_delta"]
        self.assertEqual((stats["shadow_turns"],stats["matched_shadow_turns"]), (4,2))
        self.assertEqual(stats["change_percent"], 10)
        self.assertEqual(stats["shadow_total"], 1120)
        args[1] = local(at("14:00",22)).isoformat()
        self.assertIsNone(report(self.db, compare=args)["tg_half_token_delta"]["change_percent"])

    def test_task_created_after_promise_preserves_deadline_and_single_control(self):
        p = packet(self.t)
        deadline = local(at("15:00")).isoformat()
        add_event(p, "promise", self.t, deadline=deadline)
        self.send(p)
        self.tasks.write_text(json.dumps([dict(id=11, due=None, done=False,
            priority="high", text="x", createdAt="2026-12-23T09:30:00Z")]))
        when = at("12:45")
        self.assertEqual(len(process(self.db, "queue", when)["items"]), 2)
        p["questions"][0]["task_id"] = 11
        self.send(p, when)
        self.send(p, when)
        items = process(self.db, "queue", when)["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]["id"], items[0]["task_id"], items[0]["deadline"]), (1, 11, deadline))
        self.assertEqual(self.row()["next_notification"], at("14:00"))
        self.tick(at("14:00"), at("15:00"), at("15:30"), at("18:30"))
        self.assertEqual([r["incident_id"] for r in self.rows("delivery")], [1]*4)

    def test_late_acceptance_on_restart_catches_up_once(self):
        p = packet(self.t, "P0")
        self.send(p)
        add_event(p, "accepted", at("12:25"))
        self.send(p, at("16:15"))
        self.assertEqual(self.times(), [self.t, at("16:15")])
        self.assertEqual(report(self.db)["deliveries"][-1]["reasons"], ["execution"])
        self.assertEqual(self.row()["next_notification"], at("16:25"))

    def test_p2_missed_wakeup_advances_to_next_digest(self):
        self.send(packet(self.t, "P2"))
        self.owner(self.t+5, "snooze", until=local(at("15:00")).isoformat())
        self.tick(at("08:05",24))
        self.assertEqual(self.row()["next_notification"], at("08:00",25))
        self.tick(at("18:30",24), at("08:00",25))
        self.assertEqual(self.times(), [at("08:00",25)])

    def test_installed_cli_uses_data_directory_and_survives_skill_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            skill = data / "custom/agent/skills/reaction-control"
            shutil.copytree(ROOT, skill)
            cmd = [sys.executable, "-B", str(skill/"scheduler.py")]
            subprocess.run(cmd+["start","--days","2"], cwd=tmp, check=True)
            self.assertTrue((data / "reaction-control.sqlite3").is_file())
            data.joinpath("tasks.json").write_text(json.dumps([dict(
                id=42, due=None, done=False, createdAt="2026-12-22T00:00:00Z")]))
            queue = json.loads(subprocess.check_output(cmd+["queue"], cwd=tmp))
            self.assertEqual(queue["items"][0]["task_id"], 42)
            shutil.copytree(ROOT, skill, dirs_exist_ok=True)
            self.assertEqual(json.loads(subprocess.check_output(cmd+["queue"], cwd=tmp)), queue)

    def test_late_answer_does_not_invalidate_execution_digest(self):
        p = packet(self.t)
        p["questions"][0]["type"] = "request"
        self.send(p)
        self.tick(at("14:15"), at("16:15"), at("18:30"))
        add_event(p, "answer", at("18:25"))
        p["through"] = local(at("18:45")).isoformat()
        self.send(p, at("18:45"))
        item = report(self.db)["deliveries"][-1]
        self.assertEqual(item["status"], "observed")
        self.assertEqual(item["reasons"], ["execution", "brief"])
        self.assertEqual(self.row()["next_notification"], at("08:00",24))

    def test_night_deadline_first_learned_after_evening_brief(self):
        p = packet(self.t)
        self.send(p)
        self.tick(at("14:15"), at("16:15"), at("18:30"))
        add_event(p, "promise", at("19:45"), deadline=local(at("02:00",24)).isoformat())
        p["through"] = local(at("20:00")).isoformat()
        self.send(p)
        self.assertEqual(self.times()[-1], at("20:00"))
        self.assertEqual(report(self.db)["deliveries"][-1]["reasons"], ["advance"])

    def test_read_only_task_proof_requires_matching_pair_and_keeps_response_open(self):
        task = dict(id=11, due=None, done=False, createdAt="2026-12-22T00:00:00Z")
        self.tasks.write_text(json.dumps([task]))
        self.send(packet(self.t, task_id=11))
        task["done"] = True
        self.tasks.write_text(json.dumps([task]))
        path = self.db.with_name("task-proof.sqlite3")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE events(id INTEGER,k TEXT,ref TEXT,t TEXT,proof TEXT,PRIMARY KEY(id,k,ref))")
        db.execute("INSERT INTO events VALUES(11,'plan','',?,'PRIVATE')", (local(self.t+1).isoformat(),))
        db.commit()
        process(self.db, "queue", self.t+2)
        self.assertEqual(self.row()["execution_status"], "OPEN")
        db.execute("INSERT INTO events VALUES(11,'done','',?,'PRIVATE')", (local(self.t+3).isoformat(),))
        db.commit()
        db.close()
        before = path.read_bytes()
        for delta in [4,5]:
            process(self.db, "queue", self.t+delta)
        self.assertEqual(self.row()["execution_status"], "DONE")
        self.assertEqual(self.row()["reaction_status"], "WAITING")
        self.assertEqual(self.row()["next_notification"], at("14:15"))
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn(b"PRIVATE", self.db.read_bytes())
        self.assertEqual(sum(r["kind"] == "task-proof" for r in self.rows("evidence")), 1)

    def test_execution_proof_newer_than_answer_28_and_33(self):
        for separate in [False, True]:
            with self.subTest(separate=separate), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / 'reaction-control.sqlite3'
                start(db, at("00:00"), 2)
                task = dict(id=11, due=None, done=False, createdAt="2026-12-22T00:00:00Z")
                db.with_name("tasks.json").write_text(json.dumps([task]))
                p = packet(self.t, task_id=11)
                process(db, "observe", self.t, p)
                process(db, "tick", self.t+7200)
                task["done"] = True
                db.with_name("tasks.json").write_text(json.dumps([task]))
                with sqlite3.connect(db.with_name("task-proof.sqlite3")) as proof:
                    proof.execute("CREATE TABLE events(id,k,ref,t,proof)")
                    for kind, delta in [('plan',1000),('done',1100)]:
                        proof.execute("INSERT INTO events VALUES(11,?,'',?,'proof')",
                                      (kind,local(self.t+delta).isoformat()))
                if separate:
                    add_event(p, "answer", self.t+900)
                add_event(p, "proof", self.t+900, mid=3, full_result=True, answers_question=True)
                p["through"] = local(self.t+7300).isoformat()
                for _ in range(2):
                    process(db,"observe",self.t+7300,p)
                process(db,"tick",at("18:30"))
                with transaction(db) as conn:
                    row = conn.execute('select * from incident').fetchone()
                    self.assertEqual((row['execution_status'],row['execution_at']), ("DONE",self.t+1100))
                    self.assertEqual((row['reaction_status'],row['reaction_at']), ("ANSWERED",self.t+900))
                    self.assertIsNone(row["next_notification"])
                    self.assertEqual(row["notification_count"], 1)
                self.assertEqual(report(db)["late_candidates"], [1])

    def test_stale_proof_without_answer_does_not_close_reaction(self):
        p = packet(self.t)
        self.send(p)
        add_event(p, "partial", self.t+100)
        self.send(p)
        add_event(p, "proof", self.t+30, mid=3, full_result=True)
        p["through"] = local(self.t+150).isoformat()
        self.send(p,self.t+150)
        self.assertEqual(self.row()["execution_status"], "IN_PROGRESS")
        self.assertEqual(self.row()["reaction_status"], "ACKNOWLEDGED")

    def test_verified_per_chat_in_partial_run_and_no_implicit_global_coverage(self):
        process(self.db, "queue", self.t-5)
        p = packet(self.t)
        del p["complete"]
        p["through"] = self.t * 1000 + 100
        p["chats"].append(dict(chat_id=20, results=[message(2,self.t-600,False)]))
        p["questions"].append({**question(2),"chat_id":20})
        p.update(checked=[-10],reason="scope")
        self.send(p,self.t+5)
        state = report(self.db)
        self.assertEqual((state['scans'][0]['checked'],state['scans'][0]['tracked']), (1,2))
        self.assertIsNone(state["window"]["through"])
        self.assertEqual(state["pending_checks"],2)
        q = process(self.db, "queue", self.t+1800)
        self.assertEqual({i["chat"]:i["since"] for i in q["items"]},
                         {-10:self.t-60,20:self.t-601})
        follow = dict(through=(self.t+1801)*1000,checked=[20],reason="flood",
                      questions=[], events=[], chats=[])
        self.send(follow, self.t+1810)
        self.assertEqual(report(self.db)["pending_checks"],1)
        self.send(p,self.t+1820)
        self.assertEqual(self.rows("source")[1]["checked_through"], self.t+1801)
        self.assertEqual(report(self.db)["scans"][1]["reason"],"flood")

    def test_pending_repeat_until_every_linked_chat_verified(self):
        self.send(packet(self.t))
        p = packet(self.t,same_as=1)
        p["chats"][0]["chat_id"] = p["questions"][0]["chat_id"] = 20
        self.send(p)
        self.tick(at("14:15"))
        p=dict(through=local(at("14:20")).isoformat(),chats=[],questions=[],events=[],checked=[-10])
        self.send(p)
        self.assertEqual(report(self.db)["pending_checks"],1)
        p.update(checked=[20])
        self.send(p)
        self.assertEqual(report(self.db)["pending_checks"],0)
        self.assertEqual(report(self.db)["verified_batches"],2)

    def test_partial_batch_needs_closed_chat_check_even_after_answer(self):
        p = packet(self.t)
        p["chats"].append(dict(chat_id=20, results=[message(2,self.t-600,False)]))
        p["questions"].append({**question(2),"chat_id":20})
        p.update(complete=False, checked=[20])
        self.send(p)
        add_event(p,"answer",self.t+60)
        self.send(p)
        self.assertEqual(report(self.db)["verified_batches"],0)
        self.assertIn(-10, [r["chat"] for r in process(self.db,"queue",self.t+90)["items"]])
        p["checked"] = [-10]
        self.send(p, self.t+95)
        self.assertEqual(report(self.db)["verified_batches"],1)
        self.assertEqual([r["chat"] for r in process(self.db,"queue",self.t+100)["items"]], [20])

    def test_late_execution_proof_keeps_unanswered_digest(self):
        p = packet(self.t)
        p["questions"][0]["type"] = "request"
        self.send(p)
        self.tick(at("14:15"),at("16:15"),at("18:30"))
        add_event(p,"proof",at("18:25"),full_result=True)
        p["through"] = local(at("18:45")).isoformat()
        self.send(p)
        self.assertEqual(self.row()["reaction_status"], "WAITING")
        self.assertEqual(self.row()["execution_status"], "DONE")
        self.assertEqual(report(self.db)["deliveries"][-1]["reasons"],["reaction","brief"])

    def test_missing_import_recovery_and_failed_check_rollback(self):
        process(self.db,"queue",self.t)
        p=packet(self.t)
        p.update(complete=False,checked=[-10])
        self.send(p)
        process(self.db,"queue",self.t+1800)
        p.update(through=(self.t+1850)*1000,checked=["PRIVATE"])
        with self.assertRaises(ValueError):
            self.send(p,self.t+1855)
        q=process(self.db,"queue",self.t+3600)
        self.assertEqual(q["retry_since"],self.t)
        self.assertEqual(report(self.db)["missing_imports"],[self.t+1800,self.t+3600])
        p.update(through=(self.t+3610)*1000,checked=[-10])
        self.send(p,self.t+3615)
        q=process(self.db,"queue",self.t+5400)
        self.assertNotIn("retry_since",q)
        self.assertEqual(q["items"][0]["since"],self.t+3550)

    def test_unproven_done_review_and_reopened_execution(self):
        task = dict(id=11,due=None,done=False,createdAt="2026-12-22T00:00:00Z")
        self.tasks.write_text(json.dumps([task]))
        self.send(packet(self.t,task_id=11))
        self.tasks.write_text(json.dumps([{**task,"done":True}]))
        q = process(self.db,"queue",self.t+600)
        self.assertEqual(q["items"][0]["reaction_status"], "WAITING")
        self.assertEqual(report(self.db)["task_review"],[1])
        self.tick(at("14:15"))
        self.assertEqual(report(self.db)["deliveries"][-1]["reasons"],["reaction"])
        p=packet(self.t,task_id=11)
        add_event(p,"answer",at("14:20"))
        self.send(p)
        self.assertIsNone(self.row()["next_notification"])
        self.assertEqual(self.row()["execution_status"],"OPEN")
        self.tasks.write_text(json.dumps([task]))
        process(self.db,"queue",at("14:30"))
        self.assertEqual(self.row()["next_notification"],at("18:30"))
        self.assertEqual(report(self.db)["task_review"],[])

    def test_unproven_done_p0_keeps_control(self):
        task = dict(id=11,due=None,done=False,createdAt="2026-12-22T00:00:00Z")
        self.tasks.write_text(json.dumps([task]))
        p=packet(self.t,"P0",task_id=11)
        add_event(p,"accepted",self.t+1)
        self.send(p)
        self.tasks.write_text(json.dumps([{**task,"done":True}]))
        process(self.db,"queue",self.t+600)
        self.assertEqual(self.row()["next_notification"],self.t+3601)
