"""Regressions found in a review of the whole project: things that went wrong quietly."""

import json
import os
import shutil
import socket
import sqlite3
import sys
import threading
import time

import pytest

from reifs import (api, auth, db, decisions, history, index, jobs, peers, priority, replication,
                   runner, scanner, sync, transfer, vmove)
from reifs.config import Config

from conftest import write
from test_jobs import items, run, two  # noqa: F401
from test_peers import cluster, pair  # noqa: F401
from test_replication import three  # noqa: F401

needs_rsync = pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")


def states(srv, vpath):
    return {n: (c.state, c.current) for n, c in srv.copies(vpath).items()}


# --- the change log ------------------------------------------------------------------


def test_a_removal_reaches_the_peers_even_as_the_newest_entry(cluster):  # noqa: F811
    a, b = cluster("alpha"), cluster("beta")
    pair(a, b)
    write(a.root / "keep.txt", "k")
    a.scan()
    write(a.root / "last.log1", "t")
    a.scan()
    b.sync(a)
    assert "alpha" in b.copies("/last.log1")
    a.cfg.scan.ignore = [*a.cfg.scan.ignore, "*.log1"]
    a.scan()                                      # still on disk, not indexed any more
    b.sync(a)
    assert states(a, "/last.log1") == states(b, "/last.log1") == {}


def test_entry_numbers_never_come_back(env):
    write(env.root / "a.txt", "a")
    env.scan()
    top = index.last_origin_seq(env.conn)
    with db.transaction(env.conn):
        env.conn.execute("DELETE FROM changes")
        index.log_node(env.conn, env.server_id)
    assert env.conn.execute("SELECT origin_seq FROM changes").fetchone()[0] == top + 1


def test_the_counter_starts_above_what_an_old_database_gave_out(env):
    write(env.root / "a.txt", "a")
    env.scan()
    top = env.conn.execute("SELECT MAX(origin_seq) FROM changes").fetchone()[0]
    env.conn.execute("DELETE FROM meta WHERE key = 'origin_seq'")
    env.conn.execute("DROP INDEX job_items_wanted")
    env.conn.execute("ALTER TABLE scan_state DROP COLUMN scan_id")
    env.conn.execute("PRAGMA user_version = 23")
    db.migrate(env.conn)
    assert index.last_origin_seq(env.conn) == top + 2 ** 32


def test_what_an_older_version_lost_is_repaired(cluster, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sync, "INVENTORY_PAGE", 7)
    monkeypatch.setattr(sync.inventory, "__defaults__", (7,))
    a, b = cluster("alpha"), cluster("beta")
    pair(a, b)
    for i in range(40):
        write(a.root / "d" / f"{i}.txt", f"{i}")
    a.scan()
    b.sync(a)
    with db.transaction(a.conn):       # lost: a removal, and the news of a copy
        gone = index.file_id(a.conn, "/d/3.txt")
        a.conn.execute("DELETE FROM changes WHERE ref_file = ?", (gone,))
        a.conn.execute("DELETE FROM copies WHERE file_id = ?", (gone,))
    with db.transaction(b.conn):
        fid = index.file_id(b.conn, "/d/9.txt")
        b.conn.execute("DELETE FROM copies WHERE file_id = ?", (fid,))
        b.conn.execute("DELETE FROM meta WHERE key LIKE 'compared:%'")
    b.sync(a)
    b.sync(a)
    assert b.copies("/d/3.txt") == {} and list(b.copies("/d/9.txt")) == ["alpha"]
    assert sum(1 for i in range(40) if b.copies(f"/d/{i}.txt")) == 39


# --- jobs ----------------------------------------------------------------------------


@needs_rsync
def test_cancelling_a_running_job_stops_it(two, monkeypatch):  # noqa: F811
    for i in range(6):
        write(two.root / "big" / f"{i}.bin", "q" * (i + 1))
    two.scan()
    two.cfg.transfers.batch_files = 1
    rep = jobs.create_transfer_job(two.conn, ["/big"], None, "ssd")
    after = jobs.create_transfer_job(two.conn, ["/docs/a.txt"], None, "ssd")
    flush, n = runner._Runner._flush, [0]

    def cancel_after_the_first(self, batch, r):
        flush(self, batch, r)
        n[0] += 1
        if n[0] == 1:
            other = db.open_existing(two.cfg.db_path)
            jobs.cancel_job(other, rep.job_id)
            other.close()

    monkeypatch.setattr(runner._Runner, "_flush", cancel_after_the_first)
    out = run(two)
    assert out[rep.job_id].status == "cancelled" and out[after.job_id].status == "done"
    assert sorted(i["state"] for i in items(two, rep.job_id)) == ["cancelled"] * 5 + ["done"]
    assert len(list((two.ssd / "big").iterdir())) == 1


@needs_rsync
def test_cancelling_in_the_middle_of_a_file_leaves_nothing_behind(two):  # noqa: F811
    (two.root / "big.bin").write_bytes(os.urandom(30 << 20))
    two.scan()
    two.cfg.rsync.extra_args = ["--bwlimit=5000"]
    rep = jobs.create_transfer_job(two.conn, ["/big.bin"], None, "ssd")

    def cancel():
        time.sleep(1.5)
        other = db.open_existing(two.cfg.db_path)
        jobs.cancel_job(other, rep.job_id)
        other.close()

    t = threading.Thread(target=cancel)
    began = time.monotonic()
    t.start()
    assert run(two)[rep.job_id].status == "cancelled"
    t.join()
    assert time.monotonic() - began < 5                       # the copy takes six
    assert not (two.ssd / "big.bin").exists()
    assert [p for p in (two.ssd / ".rei-fs" / "partial").rglob("*") if p.is_file()] == []


@needs_rsync
def test_half_copied_files_a_job_still_needs_are_kept(two):  # noqa: F811
    rep = jobs.create_transfer_job(two.conn, ["/docs/a.txt"], None, "ssd")
    partial = two.ssd / ".rei-fs" / "partial"
    write(partial / "a.txt", "al")
    write(partial / "old.txt", "half")
    roots = {two.conn.execute("SELECT id FROM nodes WHERE name = 'ssd'").fetchone()[0]: two.ssd}
    assert runner.clean_partials(two.conn, two.cfg, roots) == 4
    assert [p.name for p in partial.iterdir()] == ["a.txt"]
    jobs.cancel_job(two.conn, rep.job_id)
    runner.clean_partials(two.conn, two.cfg, roots)
    assert list(partial.iterdir()) == []


@needs_rsync
def test_one_broken_item_does_not_keep_the_rest_from_running(two, monkeypatch):  # noqa: F811
    bad = jobs.create_transfer_job(two.conn, ["/docs"], None, "ssd")
    good = jobs.create_transfer_job(two.conn, ["/other/c.txt"], None, "ssd")
    prepare = runner._Runner._prepare

    def broken(self, item, rep):
        if item["vpath"] == "/docs/a.txt":
            raise OSError("boom")
        return prepare(self, item, rep)

    monkeypatch.setattr(runner._Runner, "_prepare", broken)
    out = run(two)
    assert out[good.job_id].status == "done" and out[bad.job_id].done == 1
    for _ in range(two.cfg.transfers.max_attempts):
        run(two)
    assert {i["vpath"]: i["state"] for i in items(two, bad.job_id)} == {
        "/docs/a.txt": "failed", "/docs/deep/b.txt": "done"}


@needs_rsync
def test_a_waiting_job_does_not_bring_deleted_files_back(two):  # noqa: F811
    usb_id, usb = two.add_node("usb")
    rep = jobs.create_transfer_job(two.conn, ["/docs", "/other"], None, "ssd")
    last = items(two, rep.job_id)[-1]["id"]
    two.conn.execute("UPDATE job_items SET dst_node = ? WHERE id = ?", (usb_id, last))
    usb.rename(two.tmp / "unplugged")
    assert run(two)[rep.job_id].waiting == 1
    (two.ssd / "docs" / "a.txt").unlink()
    run(two)
    run(two)
    assert not (two.ssd / "docs" / "a.txt").exists()


def test_a_copy_is_on_the_disk_before_it_counts(two, monkeypatch):  # noqa: F811
    if shutil.which("rsync") is None:
        pytest.skip("rsync not installed")
    order = []
    real = transfer.flush_to_disk
    monkeypatch.setattr(transfer, "flush_to_disk", lambda *a: (order.append("disk"), real(*a)))
    record = index.record_copy
    monkeypatch.setattr(index, "record_copy", lambda *a: (order.append("record"), record(*a)))
    jobs.create_transfer_job(two.conn, ["/docs"], None, "ssd")
    run(two)
    assert order == ["disk", "record", "record"]


def test_files_are_flushed_one_by_one_where_there_is_no_syncfs(tmp_path, monkeypatch):
    synced = []
    real = os.fsync
    monkeypatch.setattr(sys, "platform", "other")
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real(fd)))
    files = [write(tmp_path / "a", "1"), write(tmp_path / "d" / "b", "2").parent]
    transfer.flush_to_disk(tmp_path, files)
    assert len(synced) == 2


def test_the_pace_of_a_job(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    pace = runner._Pace(100 << 20)
    assert pace.text(0) == "0 B of 100.0 MiB"
    clock[0] += 10
    assert pace.text(20 << 20) == "20.0 MiB of 100.0 MiB, 2.0 MiB/s, 40 s left"


def test_the_bandwidth_limit_is_for_other_servers_only(two, tmp_path):  # noqa: F811
    two.cfg.transfers.bandwidth_kib = 512
    remote = peers.RemoteSource("h", 1, "m", "u", "p")
    make = lambda r: transfer.build_command(two.cfg, two.root, two.ssd, tmp_path / "l", r)  # noqa: E731
    assert "--bwlimit=512" in make(remote)
    assert not [a for a in make(None) if a.startswith("--bwlimit")]


# --- proposals -----------------------------------------------------------------------


def test_a_cancelled_backup_is_proposed_again(three):  # noqa: F811
    n = replication.plan(three.conn, three.cfg).proposed
    job = replication.approve(three.conn, None).local_job
    jobs.cancel_job(three.conn, job)
    rows = three.conn.execute("SELECT status, message FROM wanted").fetchall()
    assert [r["status"] for r in rows] == ["open"] * n
    assert f"job #{job} was cancelled" in rows[0]["message"]
    # Automatic approval does not overrule the person who cancelled.
    three.cfg.server.auto_replicate = True
    _, approved = replication.cycle(three.conn, three.cfg)
    assert approved.items == 0
    assert replication.approve(three.conn, None).items == n


def test_backups_whose_job_failed_are_open_again(three):  # noqa: F811
    n = replication.plan(three.conn, three.cfg).proposed
    replication.approve(three.conn, None)
    three.conn.execute("UPDATE job_items SET state = 'failed', message = 'disk on fire'")
    replication.plan(three.conn, three.cfg)
    rows = three.conn.execute("SELECT message FROM wanted WHERE status = 'open'").fetchall()
    assert len(rows) == n and "disk on fire" in rows[0][0]


def test_a_backup_cancelled_on_the_other_server_is_open_again(cluster):  # noqa: F811
    a, b = cluster("alpha"), cluster("beta")
    pair(a, b)
    write(a.root / "x.txt", "x")
    a.scan()
    a.sync(b)
    b.sync(a)
    assert replication.plan(a.conn, a.cfg).proposed == 1
    assert len(replication.approve(a.conn, None).remote_jobs) == 1
    replication.plan(a.conn, a.cfg)
    assert a.conn.execute("SELECT status FROM wanted").fetchone()[0] == "approved"
    jobs.cancel_job(b.conn, b.conn.execute("SELECT id FROM jobs").fetchone()[0])
    replication.plan(a.conn, a.cfg)
    assert a.conn.execute("SELECT status FROM wanted").fetchone()[0] == "open"


# --- moves ---------------------------------------------------------------------------


def test_chunks_respect_the_size_of_a_request():
    names = ["写真" * 100 + str(i) for i in range(3000)]
    chunks = list(peers.in_chunks(names, 5000))
    assert [x for c in chunks for x in c] == names and len(chunks) > 1
    assert all(len(json.dumps(c)) < api.MAX_BODY for c in chunks)


def test_a_move_reaches_a_server_in_pieces_or_when_it_is_back(cluster, monkeypatch):  # noqa: F811
    a, b = cluster("alpha"), cluster("beta")
    pair(a, b)
    for i in range(5):
        write(a.root / "d" / f"{i}.txt", f"{i}")
        write(b.root / "d" / f"{i}.txt", f"{i}")
    a.scan(), b.scan()
    a.sync(b), b.sync(a)
    monkeypatch.setattr(vmove, "REMOTE_CHUNK", 2)
    r = vmove.apply_plan(a.conn, vmove.plan_move(a.conn, ["/d"], "/", "e"), "move")
    assert [n for _, _, n in r.remote_jobs] == [2, 2, 1] and not r.queued
    a.run_jobs(), b.run_jobs()
    assert len(list((b.root / "e").iterdir())) == 5
    a.sync(b), b.sync(a)

    real = peers.forward

    def unreachable(conn, server, method, path, *rest, **kw):
        raise peers.PeerError("cannot connect")

    monkeypatch.setattr(peers, "forward", unreachable)
    r = vmove.apply_plan(a.conn, vmove.plan_move(a.conn, ["/e"], "/", "f"), "move")
    monkeypatch.setattr(peers, "forward", real)
    assert r.queued == {"beta": 5} and not r.errors
    a.sync(b)                                                  # delivers what waited
    b.run_jobs()
    assert len(list((b.root / "f").iterdir())) == 5


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_a_file_moved_between_scan_priorities_is_not_missing(env, order):
    write(env.root / "fast" / "keep.txt", "k")
    write(env.root / "slow" / "doc.txt", "a unique document")
    write(env.root / "slow" / "keep.txt", "kk")
    env.scan()
    priority.set_priority(env.conn, "/fast", 1)
    os.rename(env.root / "slow" / "doc.txt", env.root / "fast" / "doc.txt")
    for c in order:
        scanner.scan_node(env.conn, env.cfg, env.server_id, env.root, classes={c})
    assert env.decisions() == []
    assert index.file_id(env.conn, "/slow/doc.txt") is None
    assert index.file_id(env.conn, "/fast/doc.txt") is not None


def test_an_empty_file_is_not_what_another_one_became(env):
    _, ssd = env.add_node("ssd")
    for root in (env.root, ssd):
        write(root / "a" / "empty", "")
    env.scan()
    (env.root / "a" / "empty").unlink()
    write(env.root / "b" / "something-else", "")
    env.scan()
    assert [d["kind"] for d in env.decisions()] == ["missing"]


# --- the database and the server -----------------------------------------------------


def test_a_failed_commit_does_not_swallow_later_changes(env):
    c = env.conn
    c.execute("CREATE TABLE zz(a INTEGER, b REFERENCES files(id) DEFERRABLE INITIALLY DEFERRED)")
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction(c):
            c.execute("INSERT INTO zz VALUES (1, 999999)")
    assert not c.in_transaction
    with db.transaction(c):
        db.set_meta(c, "after", "1")
    other = db.open_existing(env.cfg.db_path)
    assert db.get_meta(other, "after") == "1"
    other.close()


def test_a_silent_server_delays_nobody(cluster):  # noqa: F811
    a, b, c = cluster("alpha"), cluster("beta"), cluster("gamma")
    pair(a, b)
    pair(a, c)
    write(c.root / "new.txt", "n")
    c.scan()
    with socket.socket() as s:                  # accepts connections, never says a word
        s.bind(("127.0.0.1", 0))
        s.listen(5)
        a.conn.execute("UPDATE servers SET address = ? WHERE id = ?",
                       (f"127.0.0.1:{s.getsockname()[1]}", b.id))
        began = time.monotonic()
        a.syncer.sync_all(a.conn, wait=1.5)
        assert time.monotonic() - began < 4
        assert "gamma" in a.copies("/new.txt")
        assert b.id in a.syncer._busy
    a.syncer._busy[b.id].join(15)
    assert a.syncer._failures[b.id] == 1


def test_a_server_that_does_not_answer_is_asked_less_and_less(cluster):  # noqa: F811
    a, b = cluster("alpha"), cluster("beta")
    pair(a, b)
    a.conn.execute("UPDATE servers SET address = '127.0.0.1:1' WHERE id = ?", (b.id,))
    waits = []
    for _ in range(6):
        a.syncer.sync_all(a.conn)
        waits.append(round(a.syncer._next[b.id] - time.monotonic()))
    assert waits == [5, 10, 20, 40, 60, 60]
    a.syncer.request_sync(b.id)                 # heard of it: no more waiting
    assert not a.syncer._failures


def test_connections_between_servers_are_used_again(cluster, monkeypatch):  # noqa: F811
    a, b = cluster("alpha"), cluster("beta")
    pair(a, b)
    a.sync(b)
    monkeypatch.setattr(peers.http.client.HTTPSConnection, "connect",
                        lambda self: pytest.fail("a new connection"))
    for _ in range(3):
        a.sync(b)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_secrets_are_for_the_owner_only(env):
    for path in (env.cfg.config_path, env.cfg.db_path):
        assert path.stat().st_mode & 0o077 == 0
        path.chmod(0o644)                       # as older versions made them
    env.cfg.protect()
    for path in (env.cfg.config_path, env.cfg.db_path):
        assert path.stat().st_mode & 0o077 == 0


def test_parallel_guesses_are_not_faster(env, monkeypatch):
    env.cfg.server.password_hash = auth.hash_password("right")
    a = api.Api(env.cfg, None)
    slept = []
    monkeypatch.setattr(api.time, "sleep", lambda s: (slept.append(1), threading.Event().wait(.2)))
    codes = []

    def guess(ip):
        try:
            a.login(env.conn, {}, {"password": "wrong"}, client_ip=ip)
        except api.ApiError as e:
            codes.append(e.status)

    began = time.monotonic()
    threads = [threading.Thread(target=guess, args=("10.0.0.1",)) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes.count(401) == len(slept) and 1 <= len(slept) <= 12
    assert 429 in codes and time.monotonic() - began >= .2 * len(slept)
    a._check_password("right", env.cfg.server.password_hash, "10.0.0.2")
    assert a._logins == {}


def test_old_records_are_deleted_and_the_rest_is_kept(three, monkeypatch):  # noqa: F811
    conn = three.conn
    monkeypatch.setattr(history, "SCANS_KEPT", 3)
    for _ in range(4):
        three.scan()
    newest = conn.execute("SELECT MAX(id) FROM scans").fetchone()[0]
    old = db.now() - 200 * 86400 * 1_000_000
    replication.plan(conn, three.cfg)
    open_job = replication.approve(conn, None).local_job
    with db.transaction(conn):
        done = jobs._new_job(conn, "copy", "an old one")
        conn.execute("UPDATE jobs SET status = 'done', finished = ? WHERE id = ?", (old, done))
        recent = jobs._new_job(conn, "copy", "a recent one")
        conn.execute("UPDATE jobs SET status = 'done', finished = ? WHERE id = ?",
                     (db.now(), recent))
    assert history.prune(conn, 0) == 0
    assert history.prune(conn, 90) > 0
    assert {r[0] for r in conn.execute("SELECT id FROM jobs")} == {open_job, recent}
    per_node = [r[0] for r in conn.execute("SELECT COUNT(*) FROM scans GROUP BY node_id")]
    assert max(per_node) == 3 and conn.execute("SELECT MAX(id) FROM scans").fetchone()[0] == newest


def test_ignore_patterns(tmp_path):
    cfg = Config(home=tmp_path)
    cfg.scan.ignore = ["*.tmp", "~$*", "[ab]?", "/scratch/*"]
    ig = scanner.Ignorer(cfg.scan)
    yes = [("X.TMP", "/X.TMP"), ("~$doc", "/d/~$doc"), ("a1", "/a1"), ("f", "/scratch/f")]
    no = [("tmp", "/tmp"), ("c1", "/c1"), ("a12", "/a12"), ("scratch", "/scratch"), ("x.tmp2", "/x.tmp2")]
    assert all(ig.ignored(n, v, False) for n, v in yes)
    assert not any(ig.ignored(n, v, False) for n, v in no)
