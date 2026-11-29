"""Tests for P0-P3 sender identity normalization, attribution provenance, filtering, and status clarity."""

from __future__ import annotations

import json
import sqlite3
import time

import anyio
import pytest
from mcp import Client

from tests.fixtures import (
    SyntheticAccountEnv,
    create_reserve80_sqlite,
    make_file_xml,
    make_link_xml,
    make_quote_xml,
    modify_reserve80_sqlite,
)
from wx_observer.audit import sha256_prefix
from wx_observer.cli import main as cli_main
from wx_observer.exceptions import WxObserverError
from wx_observer.mcp_server import create_mcp_server
from wx_observer.parser import parse_message_row
from wx_observer.service import ObserverService


def _build_env_with_identity_cases(tmp_path) -> SyntheticAccountEnv:
    env = SyntheticAccountEnv(tmp_path / "wx")

    # Add a contact whose remark contains "SelfNick" to verify exact sender matching
    # and ensure duplicate-name contacts stay distinct by sender_id.
    def add_extra_contacts(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO contact (id, username, nick_name, remark, alias) VALUES (?, ?, ?, ?, ?)",
            (7, "wxid_colleague1", "ColleagueNick", "SelfNick的同事", ""),
        )

    upd_c = modify_reserve80_sqlite(env._plain_dbs["contact/contact.db"], add_extra_contacts)
    env._write_encrypted_db("contact/contact.db", upd_c, b"contact-salt")
    env.keys_file.write_text(json.dumps({"keys": env.keys_hex}, indent=2), encoding="utf-8")
    return env


def test_p0_body_and_quote_identity_normalization_and_compact_sender_ids(tmp_path) -> None:
    env = _build_env_with_identity_cases(tmp_path)
    now = int(time.time())
    month_dir = env.db_dir / env.account_id / "msg" / "file" / time.strftime("%Y-%m")
    month_dir.mkdir(parents=True, exist_ok=True)
    (month_dir / "spec.pdf").write_bytes(b"X" * 12345)

    # Group quote referencing self with a group nickname ("大数据小东西")
    quote_self_xml = make_quote_xml(
        "收到，我来看看",
        ref_type=1,
        ref_content=f"{env.own_wxid}:\n偷窥我",
        display_name="大数据小东西",
        from_usr=env.own_wxid,
        svrid="9901",
    )
    # Group quote where <chatusr> is empty and <fromusr> is @chatroom -> must NOT become sender_id
    quote_room_only_xml = (
        "<msg><appmsg><type>57</type><title>回复群消息</title><refermsg>"
        "<type>1</type><svrid>9902</svrid><displayname>群昵称X</displayname>"
        f"<fromusr>{env.room_id}</fromusr><content>hello</content>"
        "</refermsg></appmsg></msg>"
    )
    env.append_wal_messages(
        env.room_id,
        [
            (30, 1, 800, 2, now - 50, f"{env.own_wxid}:\n偷窥我"),
            (31, (57 << 32) | 49, 810, 3, now - 40, f"{env.alice_id}:\n{quote_self_xml}"),
            (32, (57 << 32) | 49, 820, 1, now - 30, f"{env.bob_id}:\n{quote_room_only_xml}"),
            (33, 1, 830, 3, now - 20, f"{env.alice_id}:\n@SelfNick check https://example.org/p0"),
            (34, 49, 840, 2, now - 10, f"{env.own_wxid}:\n{make_link_xml('MyDoc', 'desc', 'https://example.org/doc')}"),
        ],
    )

    service = ObserverService(
        db_dir=str(env.db_dir),
        keys_file=str(env.keys_file),
        state_dir=tmp_path / "state",
        temp_root=tmp_path / "pool",
    )
    try:
        full = service.get_messages(env.room_id, limit=20, detail="full", account=env.account_id)
        by_seq_full = {m["sort_seq"]: m for m in full["messages"]}
        assert by_seq_full[800]["sender_id"] == env.own_wxid
        assert by_seq_full[800]["sender_name"] == "SelfNick"
        assert by_seq_full[800]["is_self"] is True
        assert by_seq_full[800]["sender_source"] == "name2id+prefix"
        assert by_seq_full[800]["sender_mismatch"] is False

        q810 = by_seq_full[810]["quote"]
        assert q810["sender_id"] == env.own_wxid
        assert q810["sender_name"] == "SelfNick"
        assert q810["raw_sender_name"] == "大数据小东西"
        assert q810["is_self"] is True

        q820 = by_seq_full[820]["quote"]
        assert "sender_id" not in q820
        assert q820["sender_name"] == "群昵称X"

        compact = service.get_messages(env.room_id, limit=20, detail="compact", account=env.account_id)
        by_seq_cmp = {m["seq"]: m for m in compact["messages"]}
        assert by_seq_cmp[800]["sender"] == "SelfNick"
        assert by_seq_cmp[800]["sender_id"] == env.own_wxid
        assert by_seq_cmp[800]["self"] is True

        assert by_seq_cmp[810]["sender_id"] == env.alice_id
        assert by_seq_cmp[810]["quote"].startswith("SelfNick: ")
        assert by_seq_cmp[810]["quote_sender_id"] == env.own_wxid
        assert by_seq_cmp[810]["quote_self"] is True

        assert by_seq_cmp[820]["sender_id"] == env.bob_id
        assert "quote_sender_id" not in by_seq_cmp[820]

        search_cmp = service.search_messages("偷窥我", detail="compact", account=env.account_id)
        assert search_cmp["count"] == 2
        assert all("sender_id" in m for m in search_cmp["messages"])
        search_by_seq = {m["seq"]: m for m in search_cmp["messages"]}
        assert search_by_seq[800]["sender_id"] == env.own_wxid
        assert search_by_seq[810]["sender_id"] == env.alice_id
        assert search_by_seq[810]["quote_sender_id"] == env.own_wxid

        dig = service.digest(chats=[env.room_id], since="24h", account=env.account_id)
        assert any(l.get("sender_id") == env.own_wxid and l.get("self") is True for l in dig["links"])
        assert any(m.get("sender_id") == env.alice_id for m in dig["mentions"])
        assert any(a.get("sender_id") == env.bob_id for a in dig["attachments"])

        att = service.list_attachments(chats=[env.room_id], since="7d", account=env.account_id)
        assert att["attachments"][0]["sender_id"] == env.bob_id
        assert att["attachments"][0]["is_self"] is False
    finally:
        service.close()


def test_p1_exact_sender_filter_self_only_and_audit_privacy(tmp_path) -> None:
    env = _build_env_with_identity_cases(tmp_path)
    now = int(time.time())
    state_dir = tmp_path / "state"

    # Insert messages from SelfNick, SelfNick的同事, and AliceRemark in a new shard message_2.db
    def pop_msg2(conn: sqlite3.Connection) -> None:
        import hashlib
        room_tbl = "Msg_" + hashlib.md5(env.room_id.encode("utf-8")).hexdigest()
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.executemany(
            "INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)",
            [(1, "wxid_colleague1"), (2, env.own_wxid)],
        )
        conn.execute(
            f"""
            CREATE TABLE "{room_tbl}" (
                local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
                sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER,
                message_content BLOB, compress_content BLOB, packed_info_data BLOB, source TEXT
            )
            """
        )
        conn.executemany(
            f'INSERT INTO "{room_tbl}" VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, "")',
            [
                (1, 6001, 1, 910, 1, now - 20, "wxid_colleague1:\nColleague keyword alpha",),
                (2, 6002, 1, 920, 2, now - 10, f"{env.own_wxid}:\nSelf keyword alpha",),
            ],
        )

    env._write_encrypted_db("message/message_2.db", create_reserve80_sqlite(pop_msg2), b"msg2-salt")
    env.keys_file.write_text(json.dumps({"keys": env.keys_hex}, indent=2), encoding="utf-8")

    service = ObserverService(
        db_dir=str(env.db_dir),
        keys_file=str(env.keys_file),
        state_dir=state_dir,
        temp_root=tmp_path / "pool",
    )
    try:
        # Exact sender="SelfNick" must NOT match "SelfNick的同事"
        only_self_name = service.get_messages(env.room_id, sender="SelfNick", account=env.account_id)
        assert only_self_name["count"] >= 2
        assert all(m["sender_id"] == env.own_wxid for m in only_self_name["messages"])

        # Exact sender_id
        only_colleague = service.get_messages(env.room_id, sender_id="wxid_colleague1", account=env.account_id)
        assert only_colleague["count"] == 1
        assert only_colleague["messages"][0]["sender_name"] == "SelfNick的同事"

        # self_only on get_messages and search_messages
        self_hist = service.get_messages(env.room_id, self_only=True, account=env.account_id)
        assert self_hist["count"] >= 2
        assert all(m["is_self"] is True for m in self_hist["messages"])

        search_self = service.search_messages("keyword alpha", self_only=True, account=env.account_id)
        assert search_self["count"] == 1
        assert search_self["messages"][0]["sender_id"] == env.own_wxid

        search_colleague = service.search_messages(
            "keyword alpha", sender_id="wxid_colleague1", account=env.account_id
        )
        assert search_colleague["count"] == 1
        assert search_colleague["messages"][0]["sender_id"] == "wxid_colleague1"

        # Conflicting self_only + include_self=False fails closed
        with pytest.raises(WxObserverError) as exc_conf:
            service.get_messages(env.room_id, self_only=True, include_self=False, account=env.account_id)
        assert exc_conf.value.code == "invalid_sender_filter"

        with pytest.raises(WxObserverError) as exc_search_conf:
            service.search_messages("alpha", self_only=True, include_self=False, account=env.account_id)
        assert exc_search_conf.value.code == "invalid_sender_filter"

        # Audit log must hash sender and sender_id without plaintext leaks
        server = create_mcp_server(service)

        async def call_mcp() -> None:
            async with Client(server) as client:
                await client.call_tool(
                    "get_messages",
                    {"chat": env.room_id, "sender": "SelfNick的同事", "sender_id": "wxid_colleague1"},
                )

        anyio.run(call_mcp)
        audit_raw = (state_dir / "audit.jsonl").read_text(encoding="utf-8")
        assert "SelfNick的同事" not in audit_raw
        assert "wxid_colleague1" not in audit_raw
        assert sha256_prefix("SelfNick的同事") in audit_raw
        assert sha256_prefix("wxid_colleague1") in audit_raw
    finally:
        service.close()


def test_p1_name2id_mismatch_fallback_and_safe_normal_colons(tmp_path) -> None:
    # Unit check: normal "Note:\nline two" is not treated as sender prefix even in group mode
    parsed_note = parse_message_row(
        local_type=1,
        message_content="Note:\nline two",
        sender_id="wxid_alice99",
        is_group=True,
        known_usernames={"wxid_alice99", "wxid_bob88"},
    )
    assert parsed_note.content_prefix_sender is None
    assert parsed_note.text == "Note:\nline two"

    env = SyntheticAccountEnv(tmp_path / "wx")
    now = int(time.time())
    # In message_1.db: rowid 2 = self, rowid 99 = unmapped!
    env.append_wal_messages(
        env.room_id,
        [
            # Mismatch: Name2Id[2]=own_wxid, but prefix says wxid_bob88
            (40, 1, 900, 2, now - 30, f"{env.bob_id}:\nMisattributed row content"),
            # Unmapped Name2Id[99], but prefix says wxid_alice99 -> content_prefix fallback (no mismatch)
            (41, 1, 910, 99, now - 20, f"{env.alice_id}:\nUnmapped rowid fallback"),
            # Group message with normal colon text and valid Name2Id[2]=own_wxid -> no false prefix
            (42, 1, 920, 2, now - 10, "Note:\nOwn message with colon"),
        ],
    )

    service = ObserverService(
        db_dir=str(env.db_dir),
        keys_file=str(env.keys_file),
        state_dir=tmp_path / "state",
        temp_root=tmp_path / "pool",
    )
    try:
        full = service.get_messages(env.room_id, limit=20, detail="full", account=env.account_id)
        by_seq = {m["sort_seq"]: m for m in full["messages"]}

        m900 = by_seq[900]
        assert m900["sender_id"] == env.bob_id
        assert m900["sender_name"] == "BobReal"
        assert m900["is_self"] is False
        assert m900["sender_source"] == "content_prefix"
        assert m900["sender_mismatch"] is True
        assert m900["metadata"]["attribution"] == {
            "name2id_sender_id": env.own_wxid,
            "content_prefix_sender_id": env.bob_id,
            "raw_real_sender_id": 2,
        }

        m910 = by_seq[910]
        assert m910["sender_id"] == env.alice_id
        assert m910["sender_source"] == "content_prefix"
        assert m910["sender_mismatch"] is False

        m920 = by_seq[920]
        assert m920["sender_id"] == env.own_wxid
        assert m920["is_self"] is True
        assert m920["sender_source"] == "name2id"
        assert m920["sender_mismatch"] is False
        assert m920["text"] == "Note:\nOwn message with colon"

        compact = service.get_messages(env.room_id, limit=20, detail="compact", account=env.account_id)
        cmp_by_seq = {m["seq"]: m for m in compact["messages"]}
        assert cmp_by_seq[900]["sender_mismatch"] is True
        assert cmp_by_seq[900]["sender_source"] == "content_prefix"
        assert cmp_by_seq[910]["sender_source"] == "content_prefix"
        assert "sender_mismatch" not in cmp_by_seq[910]
        assert "sender_source" not in cmp_by_seq[920]

        ver = service.verify(account=env.account_id)
        assert ver["attribution_check"]["mismatches"] >= 1
        assert any("mismatch" in w.lower() for w in ver["warnings"])
    finally:
        service.close()


def test_p2_digest_top_senders_by_wxid_and_status_db_roles(tmp_path) -> None:
    env = SyntheticAccountEnv(tmp_path / "wx")
    now = int(time.time())

    # Put two distinct contacts with the SAME display_name ("SameLabel") in message_2.db
    def pop_msg2(conn: sqlite3.Connection) -> None:
        import hashlib
        room_tbl = "Msg_" + hashlib.md5(env.room_id.encode("utf-8")).hexdigest()
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.executemany(
            "INSERT INTO Name2Id (rowid, user_name) VALUES (?, ?)",
            [(1, "wxid_duplicate1"), (2, "wxid_duplicate2")],
        )
        conn.execute(
            f"""
            CREATE TABLE "{room_tbl}" (
                local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER,
                sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER,
                message_content BLOB, compress_content BLOB, packed_info_data BLOB, source TEXT
            )
            """
        )
        conn.executemany(
            f'INSERT INTO "{room_tbl}" VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, "")',
            [
                (1, 7001, 1, 950, 1, now - 40, "wxid_duplicate1:\nMsg 1 from dup1"),
                (2, 7002, 1, 951, 1, now - 30, "wxid_duplicate1:\nMsg 2 from dup1"),
                (3, 7003, 1, 952, 2, now - 20, "wxid_duplicate2:\nMsg 1 from dup2"),
            ],
        )

    env._write_encrypted_db("message/message_2.db", create_reserve80_sqlite(pop_msg2), b"msg2-salt")
    # Also add an unkeyed optional FTS database
    (env.storage_dir / "message" / "message_fts.db").write_bytes(b"Z" * 4096)
    env.keys_file.write_text(json.dumps({"keys": env.keys_hex}, indent=2), encoding="utf-8")

    service = ObserverService(
        db_dir=str(env.db_dir),
        keys_file=str(env.keys_file),
        state_dir=tmp_path / "state",
        temp_root=tmp_path / "pool",
    )
    try:
        dig = service.digest(chats=[env.room_id], since="24h", account=env.account_id)
        per_chat_senders = dig["per_chat"][0]["top_senders"]
        dup_entries = [s for s in per_chat_senders if s["sender"] == "SameLabel"]
        assert len(dup_entries) == 2
        assert {s["sender_id"]: s["count"] for s in dup_entries} == {
            "wxid_duplicate1": 2,
            "wxid_duplicate2": 1,
        }

        status = service.get_status(account=env.account_id)["status"]
        assert status["ready"] is True
        assert status["search_uses_fts"] is False
        assert status["required_dbs"] == 5
        assert status["keyed_required_dbs"] == 5
        assert status["unkeyed_required_dbs"] == []
        assert status["unkeyed_optional_dbs"] == ["message/message_fts.db"]
    finally:
        service.close()


def test_p3_explain_message_and_cli(tmp_path, capsys) -> None:
    env = SyntheticAccountEnv(tmp_path / "wx")
    now = int(time.time())
    quote_xml = make_quote_xml(
        "同意",
        ref_type=1,
        ref_content=f"{env.own_wxid}:\n原文",
        display_name="大数据小东西",
        from_usr=env.own_wxid,
    )
    env.append_wal_messages(
        env.room_id,
        [
            (40, 1, 900, 2, now - 30, f"{env.bob_id}:\nMismatch msg"),
            (41, (57 << 32) | 49, 910, 3, now - 20, f"{env.alice_id}:\n{quote_xml}"),
        ],
    )

    service = ObserverService(
        db_dir=str(env.db_dir),
        keys_file=str(env.keys_file),
        state_dir=tmp_path / "state",
        temp_root=tmp_path / "pool",
    )
    try:
        # 1. Explain mismatch row via chat + seq
        exp_mis = service.explain_message(env.room_id, seq=900, account=env.account_id)
        assert exp_mis["ok"] is True
        attr = exp_mis["attribution"]
        assert attr["raw_real_sender_id"] == 2
        assert attr["name2id_user_name"] == env.own_wxid
        assert attr["content_prefix_sender_id"] == env.bob_id
        assert attr["prefix_matches_name2id"] is False
        assert attr["resolved_sender_id"] == env.bob_id
        assert attr["sender_source"] == "content_prefix"
        assert attr["sender_mismatch"] is True
        assert attr["confidence"] == "low"
        assert attr["contact"]["nick_name"] == "BobReal"

        # 2. Explain quoted message via full event_id WITHOUT passing chat
        msgs = service.get_messages(env.room_id, limit=10, detail="full", account=env.account_id)
        ev_910 = [m for m in msgs["messages"] if m["sort_seq"] == 910][0]
        exp_q = service.explain_message(message_id=ev_910["event_id"], account=env.account_id)
        assert exp_q["ok"] is True
        assert exp_q["attribution"]["confidence"] == "high"
        assert exp_q["attribution"]["prefix_matches_name2id"] is True
        assert exp_q["quote_attribution"]["raw_refermsg"]["displayname"] == "大数据小东西"
        assert exp_q["quote_attribution"]["resolved"]["sender_name"] == "SelfNick"
        assert exp_q["quote_attribution"]["resolved"]["is_self"] is True
    finally:
        service.close()

    rc = cli_main([
        "--db-dir", str(env.db_dir),
        "--keys-file", str(env.keys_file),
        "--state-dir", str(tmp_path / "cli_state"),
        "explain",
        "--account", env.account_id,
        "--chat", env.room_id,
        "--seq", "900",
        "--json",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["attribution"]["sender_mismatch"] is True
