#!/usr/bin/env python3
"""Unit tests for agy_hub_sync.py using isolated temporary directories."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agy_hub_sync as mod


def build_raw_summary(tid: str, title: str) -> bytes:
    return mod.encode_wire([
        (1, 2, title.encode("utf-8")),
        (4, 2, tid.encode("utf-8")),
    ])


def build_agyhub_pb(entries: list[tuple[str, bytes]]) -> bytes:
    fields: list[tuple[int, int, bytes | int]] = []
    for cid, raw_sum in entries:
        entry_bytes = mod.encode_wire([(1, 2, cid.encode("utf-8")), (2, 2, raw_sum)])
        fields.append((1, 2, entry_bytes))
        ts_bytes = mod.encode_wire([(1, 2, cid.encode("utf-8")), (2, 0, 1796110000)])
        fields.append((2, 2, ts_bytes))
    return mod.encode_wire(fields)


def make_session_db(path: str, cid: str, tid: str, project_id: str, workspace_uri: str, step_count: int) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE trajectory_meta (trajectory_id TEXT, cascade_id TEXT, trajectory_type INT, source INT)")
    conn.execute("INSERT INTO trajectory_meta VALUES (?, ?, 4, 1)", (tid, cid))
    conn.execute("CREATE TABLE steps (idx INT PRIMARY KEY)")
    conn.executemany("INSERT INTO steps VALUES (?)", [(i,) for i in range(step_count)])
    conn.execute("CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY, data BLOB)")
    tmb = mod.encode_wire([
        (6, 2, cid.encode("utf-8")),
        (7, 2, workspace_uri.encode("utf-8")),
        (18, 2, project_id.encode("utf-8")),
    ])
    conn.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (tmb,))
    conn.commit()
    conn.close()


class TestAgyHubSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.app_dir = os.path.join(self.root, "antigravity")
        self.projects_dir = os.path.join(self.root, "projects")
        os.makedirs(os.path.join(self.app_dir, "conversations"))
        os.makedirs(os.path.join(self.app_dir, "annotations"))
        os.makedirs(os.path.join(self.app_dir, "brain"))
        os.makedirs(self.projects_dir)

        self.proj_id = "11111111-1111-1111-1111-111111111111"
        with open(os.path.join(self.projects_dir, f"{self.proj_id}.json"), "w", encoding="utf-8") as f:
            json.dump({
                "id": self.proj_id,
                "name": "test-proj",
                "projectResources": {"resources": [{"folderUri": "file:///tmp/test-proj"}]},
            }, f)

        self.id_synced = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        self.id_drifted = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        self.id_child = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        self.id_side_q = "dddddddd-dddd-dddd-dddd-dddddddddddd"

        make_session_db(
            os.path.join(self.app_dir, "conversations", f"{self.id_synced}.db"),
            self.id_synced, "10000000-0000-0000-0000-000000000001", self.proj_id, "file:///tmp/test-proj", 20,
        )
        make_session_db(
            os.path.join(self.app_dir, "conversations", f"{self.id_drifted}.db"),
            self.id_drifted, "20000000-0000-0000-0000-000000000002", self.proj_id, "file:///tmp/test-proj", 50,
        )
        make_session_db(
            os.path.join(self.app_dir, "conversations", f"{self.id_child}.db"),
            self.id_child, "30000000-0000-0000-0000-000000000003", self.proj_id, "file:///tmp/test-proj", 10,
        )
        make_session_db(
            os.path.join(self.app_dir, "conversations", f"{self.id_side_q}.db"),
            self.id_side_q, "40000000-0000-0000-0000-000000000004", self.proj_id, "file:///tmp/test-proj", 5,
        )

        # Annotations (synced links side_question)
        with open(os.path.join(self.app_dir, "annotations", f"{self.id_synced}.pbtxt"), "w", encoding="utf-8") as f:
            f.write(f'title:"Synced Chat"  last_user_view_time:{{seconds:1796100000  nanos:0}}  side_question_cascade_ids:"{self.id_side_q}"')
        with open(os.path.join(self.app_dir, "annotations", f"{self.id_drifted}.pbtxt"), "w", encoding="utf-8") as f:
            f.write('title:"Drifted Chat"  last_user_view_time:{seconds:1796110000  nanos:0}')

        # Transcripts (drifted has newer mtime, 2 CHECKPOINTs, and token counts)
        for cid, comp_count, inp, cache, out_tok in [
            (self.id_synced, 0, 1000, 9000, 200),
            (self.id_drifted, 2, 4000, 196000, 1500),
        ]:
            log_dir = os.path.join(self.app_dir, "brain", cid, ".system_generated", "logs")
            os.makedirs(log_dir)
            tr_path = os.path.join(log_dir, "transcript.jsonl")
            with open(tr_path, "w", encoding="utf-8") as f:
                for i in range(comp_count):
                    f.write(json.dumps({"type": "CHECKPOINT", "step_index": i * 10}) + "\n")
                f.write(json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "step_index": 49,
                    "model": "gemini-4-neon-high",
                    "input_tokens": inp,
                    "cache_read_tokens": cache,
                    "output_tokens": out_tok,
                    "created_at": "2026-12-01T10:00:00Z",
                }) + "\n")
            if cid == self.id_synced:
                # Set synced transcript mtime matching old summary timestamp
                os.utime(tr_path, (1764400000, 1764400000))
                os.utime(os.path.join(self.app_dir, "conversations", f"{cid}.db"), (1764400000, 1764400000))

        # Write artifact in drifted brain
        with open(os.path.join(self.app_dir, "brain", self.id_drifted, "report.md"), "w", encoding="utf-8") as f:
            f.write("# Report\n")

        # Summaries DB: drifted has old summary timestamp (2025-11-29) & mismatched trajectory_id
        sconn = sqlite3.connect(os.path.join(self.app_dir, "conversation_summaries.db"))
        sconn.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, title TEXT, step_count INT, last_modified_time TEXT, "
            "workspace_uris TEXT, status TEXT, source TEXT, project_id TEXT, parent_conversation_id TEXT, raw_summary BLOB)"
        )
        raw_synced = build_raw_summary("10000000-0000-0000-0000-000000000001", "Synced Chat")
        raw_drifted = build_raw_summary("99999999-9999-9999-9999-999999999999", "Drifted Chat")
        raw_child = build_raw_summary("30000000-0000-0000-0000-000000000003", "Child")
        sconn.execute(
            "INSERT INTO conversation_summaries VALUES (?, 'Synced Chat', 20, '2025-11-29 07:06:40+00:00', ?, 'CASCADE_RUN_STATUS_IDLE', '', ?, '', ?)",
            (self.id_synced, json.dumps(["file:///tmp/test-proj"]), self.proj_id, raw_synced),
        )
        sconn.execute(
            "INSERT INTO conversation_summaries VALUES (?, 'Drifted Chat', 12, '2025-11-29 07:06:40+00:00', ?, 'CASCADE_RUN_STATUS_IDLE', '', ?, '', ?)",
            (self.id_drifted, json.dumps(["file:///tmp/test-proj"]), self.proj_id, raw_drifted),
        )
        sconn.execute(
            "INSERT INTO conversation_summaries VALUES (?, 'Child', 10, '2025-11-29 07:06:40+00:00', ?, 'CASCADE_RUN_STATUS_IDLE', '', ?, ?, ?)",
            (self.id_child, json.dumps(["file:///tmp/test-proj"]), self.proj_id, self.id_drifted, raw_child),
        )
        sconn.commit()
        sconn.close()

        pb_bytes = build_agyhub_pb([(self.id_synced, raw_synced), (self.id_drifted, raw_drifted)])
        with open(os.path.join(self.app_dir, "agyhub_summaries_proto.pb"), "wb") as f:
            f.write(pb_bytes)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _field1_keys(self, pb_bytes: bytes) -> set[str]:
        keys: set[str] = set()
        for fn, wt, val in mod.parse_wire(pb_bytes):
            if fn == 1 and wt == 2 and isinstance(val, bytes):
                for sf, sw, sv in mod.parse_wire(val):
                    if sf == 1 and sw == 2 and isinstance(sv, bytes):
                        keys.add(sv.decode("utf-8"))
        return keys

    def test_protobuf_roundtrip_and_filter(self) -> None:
        pb_path = os.path.join(self.app_dir, "agyhub_summaries_proto.pb")
        with open(pb_path, "rb") as f:
            pb_bytes = f.read()
        self.assertEqual(mod.encode_wire(mod.parse_wire(pb_bytes)), pb_bytes)
        filtered, removed = mod.filter_agyhub_pb(pb_bytes, {self.id_drifted})
        self.assertEqual(removed, 1)
        self.assertEqual(self._field1_keys(filtered), {self.id_synced})

    def test_check_detects_drift_tokens_and_filters_children(self) -> None:
        state = mod.collect_state(
            self.app_dir,
            self.projects_dir,
            workspace_filter="/tmp/test-proj",
            skip_live_rpc=True,
        )
        ids = [s["id"] for s in state["sessions"]]
        self.assertEqual(set(ids), {self.id_synced, self.id_drifted})
        self.assertEqual([d["id"] for d in state["drifted_sessions"]], [self.id_drifted])

        drifted = next(s for s in state["sessions"] if s["id"] == self.id_drifted)
        self.assertTrue(drifted["workspace_match"])
        self.assertEqual(drifted["context_tokens"], 200000)
        self.assertEqual(drifted["output_tokens"], 1500)
        self.assertEqual(drifted["compaction_count"], 2)
        self.assertAlmostEqual(drifted["cache_hit_ratio"], 0.98)
        self.assertIn("trajectory_id_mismatch", drifted["drift_reasons"])
        self.assertIn("transcript_newer_than_hub", drifted["drift_reasons"])
        self.assertEqual(drifted["artifacts"][0]["name"], "report.md")

        rc = mod.main(["--app-dir", self.app_dir, "--projects-dir", self.projects_dir, "--offline", "check"])
        self.assertEqual(rc, 2)

    def test_reload_and_rollback_cycle(self) -> None:
        pb_path = os.path.join(self.app_dir, "agyhub_summaries_proto.pb")
        with open(pb_path, "rb") as f:
            orig_pb = f.read()

        rc = mod.main([
            "--app-dir", self.app_dir,
            "--projects-dir", self.projects_dir,
            "--offline",
            "reload", "--yes", "--no-process-control",
        ])
        self.assertEqual(rc, 0)

        # Verify drifted row was removed from summaries DB and PB
        sconn = sqlite3.connect(os.path.join(self.app_dir, "conversation_summaries.db"))
        rows = [r[0] for r in sconn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()]
        sconn.close()
        self.assertNotIn(self.id_drifted, rows)
        self.assertIn(self.id_synced, rows)
        with open(pb_path, "rb") as f:
            new_pb = f.read()
        self.assertEqual(self._field1_keys(new_pb), {self.id_synced})

        backups = [
            os.path.join(self.root, d)
            for d in os.listdir(self.root)
            if d.startswith("antigravity_backup_")
        ]
        self.assertEqual(len(backups), 1)

        rc_rb = mod.main([
            "--app-dir", self.app_dir,
            "--projects-dir", self.projects_dir,
            "--offline",
            "rollback", backups[0], "--yes", "--no-process-control",
        ])
        self.assertEqual(rc_rb, 0)
        with open(pb_path, "rb") as f:
            restored_pb = f.read()
        self.assertEqual(restored_pb, orig_pb)

        sconn = sqlite3.connect(os.path.join(self.app_dir, "conversation_summaries.db"))
        rows_after = [r[0] for r in sconn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()]
        sconn.close()
        self.assertIn(self.id_drifted, rows_after)


if __name__ == "__main__":
    unittest.main()
