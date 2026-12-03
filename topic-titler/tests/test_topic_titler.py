"""topic-titler 回归测试（标准库 unittest，随仓库分发，不打入安装缓存清单）。

用法：
    TOPIC_TITLER_MODULE_DIR=<含 topic_titler.py 的目录> \
        python3 -m unittest -v test_topic_titler
"""
import argparse
import contextlib
import importlib.util
import http.client
import io
import json
import os
import socket
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True  # 不在被测目录产生 __pycache__

MODULE_DIR = Path(os.environ.get(
    "TOPIC_TITLER_MODULE_DIR",
    str(Path(__file__).resolve().parent.parent / "scripts")))
TITLE = "🧩 测试对象｜目标"
TASKS_DDL = None
_real = Path.home() / ".zcode" / "v2" / "tasks-index.sqlite"
if _real.exists():  # 用真实表结构建夹具，保证插件 SQL 与线上一致
    _con = sqlite3.connect(f"file:{_real}?mode=ro", uri=True)
    TASKS_DDL = _con.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()[0]
    _con.close()


def load_module():
    spec = importlib.util.spec_from_file_location(
        "topic_titler_under_test", MODULE_DIR / "topic_titler.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


t = load_module()


class Sandbox(unittest.TestCase):
    """把模块里的数据目录、会话库、任务索引都指到临时位置。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.db_path = self.root / "db.sqlite"
        self.task_path = self.root / "tasks-index.sqlite"
        patches = [
            mock.patch.object(t, "DATA_DIR", self.data),
            mock.patch.object(t, "USAGE_PATH", self.data / "logs" / "usage.json"),
            mock.patch.object(t, "DB_PATH", self.db_path),
            mock.patch.object(t, "TASK_INDEX_PATH", self.task_path),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def make_session_db(self, rows):
        """rows: (id, title, title_source)，每个会话带一轮用户消息。"""
        con = sqlite3.connect(self.db_path)
        con.executescript("""
            CREATE TABLE session (id text primary key, parent_id text, directory text not null default '',
                title text not null, title_source text not null default 'first_input',
                title_message_id text, time_title_updated integer, time_deleted integer);
            CREATE TABLE message (id text primary key, session_id text not null, sequence integer, data text not null);
            CREATE TABLE part (id text primary key, message_id text not null, session_id text not null,
                sequence integer, data text not null);
        """)
        for sid, title, source in rows:
            con.execute("INSERT INTO session (id, title, title_source) VALUES (?,?,?)", (sid, title, source))
            con.execute("INSERT INTO message VALUES (?,?,?,?)",
                        ("msg_" + sid, sid, 0, json.dumps({"role": "user"})))
            con.execute("INSERT INTO part VALUES (?,?,?,?,?)", ("part_" + sid, "msg_" + sid, sid, 0,
                        json.dumps({"type": "text", "text": "请帮我分析插件的问题并给出优化方案"})))
        con.commit()
        con.close()

    def make_tasks_db(self, task_id, title, source="generated", overridden=0):
        con = sqlite3.connect(self.task_path)
        con.executescript(TASKS_DDL or """
            CREATE TABLE tasks (workspace_key text, workspace_path text, task_id text primary key,
                title text not null default '', title_overridden integer not null default 0,
                cli_title text, cli_title_source text, created_at integer, updated_at integer,
                cli_updated_at integer);
        """)
        con.execute("INSERT INTO tasks (workspace_key, workspace_path, task_id, title, cli_title, "
                    "cli_title_source, title_overridden, created_at, updated_at, cli_updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    ("/ws", "/ws", task_id, title, title, source, overridden, 1, 1, 1))
        con.commit()
        con.close()

    def task_row(self, task_id):
        con = sqlite3.connect(f"file:{self.task_path}?mode=ro", uri=True)
        try:
            return con.execute("SELECT title, cli_title, cli_title_source, title_overridden, cli_updated_at "
                               "FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        finally:
            con.close()

    def write_state(self, task_id, **state):
        (self.data / "threads").mkdir(exist_ok=True)
        (self.data / "threads" / f"{task_id}.json").write_text(json.dumps(state), encoding="utf-8")

    def db_title(self, sid):
        con = t.db_connect()
        try:
            row = t.read_session_row(con, sid)
            return row["title"], row["title_source"]
        finally:
            con.close()


class SyncTaskIndexTest(Sandbox):
    def test_generated_title_is_written_with_protection_lock(self):
        self.make_tasks_db("s1", "旧标题")
        t.sync_task_index("s1", TITLE, "generated")
        self.assertEqual(self.task_row("s1")[:4], (TITLE, TITLE, "custom", 1))

    def test_second_generated_sync_overrides_own_lock(self):
        # 首次写入布锁后，后续精炼标题（generated）必须仍能到达任务索引：
        # 宿主没有任何清锁路径，限定 overridden=0 才可覆盖会让列表冻结在首个标题。
        self.make_tasks_db("s1", "旧标题")
        t.sync_task_index("s1", "🧩 首个对象｜首个目标", "generated")
        t.sync_task_index("s1", "🧩 精炼对象｜精炼目标", "generated")
        self.assertEqual(self.task_row("s1")[:4],
                         ("🧩 精炼对象｜精炼目标", "🧩 精炼对象｜精炼目标", "custom", 1))

    def test_custom_title_forces_override(self):
        self.make_tasks_db("s1", "旧标题")
        t.sync_task_index("s1", TITLE, "custom")
        self.assertEqual(self.task_row("s1")[:4], (TITLE, TITLE, "custom", 1))


class EnsureTaskIndexTest(Sandbox):
    def test_backfills_lock_on_legacy_row(self):
        self.make_tasks_db("s1", TITLE, source="generated", overridden=0)
        t.ensure_task_index("s1", TITLE, "generated")
        self.assertEqual(self.task_row("s1")[:4], (TITLE, TITLE, "custom", 1))

    def test_skips_write_when_already_protected(self):
        self.make_tasks_db("s1", TITLE, source="custom", overridden=1)
        with mock.patch.object(t, "sync_task_index", side_effect=AssertionError("不应写库")):
            t.ensure_task_index("s1", TITLE, "generated")

    def test_fallback_write_updates_stale_locked_row(self):
        # 行已带锁但标题过期（如宿主回写竞态后）时，兜底写要能更新而不是被自己的锁挡住。
        self.make_tasks_db("s1", "🧩 旧对象｜旧目标", source="custom", overridden=1)
        t.ensure_task_index("s1", "🧩 新对象｜新目标", "generated")
        self.assertEqual(self.task_row("s1")[:4],
                         ("🧩 新对象｜新目标", "🧩 新对象｜新目标", "custom", 1))


class ProcessSessionTest(Sandbox):
    KEEP = ({"action": "keep", "title": TITLE, "reason": "标题仍准确"}, {"prompt_tokens": 1, "completion_tokens": 1})
    RENAME = ({"action": "rename", "title": TITLE, "reason": "换主线"}, {"prompt_tokens": 1, "completion_tokens": 1})

    def test_untracked_custom_title_is_locked_without_model_call(self):
        self.make_session_db([("s1", "每月1号制度文档同步检查", "custom")])
        with mock.patch.object(t, "call_model", side_effect=AssertionError("不应调用模型")):
            result = t.process_session("s1", t.load_config(), apply=True)
        self.assertEqual(result["status"], "manual_title")
        self.assertTrue(json.loads((self.data / "threads" / "s1.json").read_text())["locked"])
        self.assertEqual(self.db_title("s1"), ("每月1号制度文档同步检查", "custom"))

    def test_unlocked_custom_title_can_still_be_renamed(self):
        self.make_session_db([("s1", "自定义旧名", "custom")])
        self.write_state("s1", locked=False, last_seen_title="自定义旧名", last_user_msg_id="msg_s1")
        with mock.patch.object(t, "call_model", return_value=self.RENAME):
            result = t.process_session("s1", t.load_config(), apply=True)
        self.assertEqual(result["status"], "renamed")
        self.assertEqual(self.db_title("s1"), (TITLE, "generated"))

    def test_user_renamed_session_leaves_task_row_alone(self):
        # 用户改名的保护层级在会话库守卫：custom 会话先被锁定，任务行根本不该被触碰。
        self.make_session_db([("s1", "用户手动改名", "custom")])
        self.make_tasks_db("s1", "用户手动改名", source="custom", overridden=1)
        with mock.patch.object(t, "call_model", side_effect=AssertionError("不应调用模型")):
            result = t.process_session("s1", t.load_config(), apply=True)
        self.assertEqual(result["status"], "manual_title")
        self.assertEqual(self.task_row("s1")[:4], ("用户手动改名", "用户手动改名", "custom", 1))

    def test_kept_title_reasserts_protection_lock(self):
        self.make_session_db([("s1", TITLE, "generated")])
        self.make_tasks_db("s1", TITLE, source="generated", overridden=0)
        self.write_state("s1", last_seen_title=TITLE, last_user_msg_id="msg_s1")
        with mock.patch.object(t, "call_model", return_value=self.KEEP):
            result = t.process_session("s1", t.load_config(), apply=True)
        self.assertEqual(result["status"], "kept")
        self.assertEqual(self.task_row("s1")[:4], (TITLE, TITLE, "custom", 1))


class CallModelTest(unittest.TestCase):
    def setUp(self):
        self.config = dict(t.DEFAULTS, api_key="test-key")

    @staticmethod
    def reply():
        body = {"choices": [{"message": {"content": '{"action":"keep","title":"","reason":"ok"}'}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        return io.BytesIO(json.dumps(body).encode())

    @staticmethod
    def http_error(code, retry_after=None):
        headers = Message()
        if retry_after is not None:
            headers["Retry-After"] = str(retry_after)
        return urllib.error.HTTPError("https://example.invalid", code, "err", headers, None)

    def call(self, side_effect):
        with mock.patch.object(t.urllib.request, "urlopen", side_effect=side_effect) as up, \
                mock.patch.object(t.time, "sleep") as sleep:
            candidate, usage = t.call_model(self.config, {"recent_turns": []})
        return candidate, up, sleep

    def test_retries_after_429_then_succeeds(self):
        candidate, up, sleep = self.call([self.http_error(429), self.reply()])
        self.assertEqual(candidate["action"], "keep")
        self.assertEqual(up.call_count, 2)
        sleep.assert_called_once()

    def test_honors_retry_after_header(self):
        _, _, sleep = self.call([self.http_error(429, retry_after=2), self.reply()])
        sleep.assert_called_once_with(2.0)

    def test_retries_after_timeout_then_succeeds(self):
        candidate, up, _ = self.call([socket.timeout("The read operation timed out"), self.reply()])
        self.assertEqual(candidate["action"], "keep")
        self.assertEqual(up.call_count, 2)

    def test_retries_after_truncated_response_then_succeeds(self):
        truncated = http.client.IncompleteRead(b'{"choices": [', 100)
        candidate, up, _ = self.call([truncated, self.reply()])
        self.assertEqual(candidate["action"], "keep")
        self.assertEqual(up.call_count, 2)

    def test_gives_up_after_transient_failures(self):
        with mock.patch.object(t.urllib.request, "urlopen", side_effect=[self.http_error(429)] * 5) as up, \
                mock.patch.object(t.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError):
                t.call_model(self.config, {"recent_turns": []})
        self.assertEqual(up.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_does_not_retry_client_error(self):
        with mock.patch.object(t.urllib.request, "urlopen", side_effect=[self.http_error(400)] * 5) as up, \
                mock.patch.object(t.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError):
                t.call_model(self.config, {"recent_turns": []})
        self.assertEqual(up.call_count, 1)
        sleep.assert_not_called()


class EarlyHookTest(Sandbox):
    PAYLOAD = {"hook_event_name": "UserPromptSubmit", "session_id": "s1"}

    def run_early(self):
        with mock.patch.object(t.sys, "stdin", io.StringIO(json.dumps(self.PAYLOAD))), \
                mock.patch.object(t, "_spawn_worker") as spawn:
            rc = t.cmd_early()
        return rc, spawn

    def test_tracked_session_does_not_spawn_worker(self):
        self.write_state("s1", last_seen_title=TITLE)
        rc, spawn = self.run_early()
        self.assertEqual(rc, 0)
        spawn.assert_not_called()

    def test_untracked_session_spawns_worker(self):
        rc, spawn = self.run_early()
        self.assertEqual(rc, 0)
        spawn.assert_called_once_with("early-worker", "s1")

    def test_writes_no_entry_diagnostic_log(self):
        self.run_early()
        self.assertFalse((self.data / "logs" / "early-entry.jsonl").exists())


class LockUnlockTest(Sandbox):
    def test_unlock_refreshes_baseline_and_resumes_naming(self):
        # 锁定后用户又改过名（基线过期）：unlock 须把基线刷新为当前标题，
        # 否则守卫下一轮立即重新锁定，「恢复自动命名」等于没按。
        self.make_session_db([("s1", "用户新改名", "custom")])
        self.make_tasks_db("s1", "用户新改名", source="custom", overridden=1)
        self.write_state("s1", locked=True, lock_reason="检测到自定义标题",
                         last_seen_title="锁定时的旧名")
        with mock.patch.object(t.sys, "stdin", io.StringIO()), \
                contextlib.redirect_stdout(io.StringIO()):
            t.cmd_lock_unlock(argparse.Namespace(session="s1", cwd=None), lock=False)
        state = json.loads((self.data / "threads" / "s1.json").read_text())
        self.assertFalse(state["locked"])
        self.assertEqual(state["last_seen_title"], "用户新改名")
        rename = ({"action": "rename", "title": TITLE, "reason": "换主线"},
                  {"prompt_tokens": 1, "completion_tokens": 1})
        with mock.patch.object(t, "call_model", return_value=rename):
            result = t.process_session("s1", t.load_config(), apply=True)
        self.assertEqual(result["status"], "renamed")
        self.assertEqual(self.task_row("s1")[0], TITLE)


if __name__ == "__main__":
    unittest.main()
