import time

from reifs import jobs, priority, runner, synchronous, tolerance

from conftest import write


def setup(env, root="/live"):
    _, ssd = env.add_node("ssd")
    write(env.root / "live" / "a.txt", "v1", mtime=1_000_000)
    write(ssd / "live" / "a.txt", "v1", mtime=1_000_000)
    env.scan()
    priority.set_priority(env.conn, root, priority.SYNCHRONOUS)
    return ssd


def run_jobs(env):
    runner.run_jobs(env.conn, env.cfg)


def test_a_change_is_copied_to_the_other_node_without_a_decision(env):
    ssd = setup(env)
    synchronous.run(env.conn, env.cfg, full=True)
    write(env.root / "live" / "a.txt", "v2 newer", mtime=2_000_000)
    env.scan()
    assert env.decisions("divergent") == []                    # no question is asked
    assert synchronous.run(env.conn, env.cfg) == 1
    run_jobs(env)
    assert (ssd / "live" / "a.txt").read_text() == "v2 newer"
    # the job is not listed
    assert env.conn.execute("SELECT COUNT(*) FROM jobs WHERE hidden = 0").fetchone()[0] == 0
    assert env.conn.execute("SELECT COUNT(*) FROM jobs WHERE hidden = 1").fetchone()[0] == 1


def test_the_newest_version_wins_whichever_node_has_it(env):
    ssd = setup(env)
    write(ssd / "live" / "a.txt", "from ssd, newest", mtime=3_000_000)
    write(env.root / "live" / "a.txt", "from srv", mtime=2_000_000)
    env.scan()
    synchronous.run(env.conn, env.cfg, full=True)
    run_jobs(env)
    assert (env.root / "live" / "a.txt").read_text() == "from ssd, newest"


def test_new_files_go_to_the_nodes_holding_the_directory_only(env):
    ssd = setup(env)
    _, usb = env.add_node("usb")                               # holds nothing of /live
    write(env.root / "live" / "new.txt", "n", mtime=1_500_000)
    env.scan()
    synchronous.run(env.conn, env.cfg, full=True)
    run_jobs(env)
    assert (ssd / "live" / "new.txt").read_text() == "n"
    assert not (usb / "live").exists()


def test_nothing_is_deleted_or_brought_back(env):
    ssd = setup(env)
    (ssd / "live" / "a.txt").unlink()                          # deleted on one node
    env.scan()
    synchronous.run(env.conn, env.cfg, full=True)
    run_jobs(env)
    assert not (ssd / "live" / "a.txt").exists()               # not restored
    assert (env.root / "live" / "a.txt").exists()              # and not deleted elsewhere


def test_tolerant_and_unmarked_paths_are_left_alone(env):
    ssd = setup(env)
    tolerance.set_tolerance(env.conn, "/live", True)
    write(env.root / "live" / "a.txt", "v2", mtime=2_000_000)
    env.scan()
    assert synchronous.run(env.conn, env.cfg, full=True) == 0
    priority.set_priority(env.conn, "/live", None)
    assert synchronous.run(env.conn, env.cfg, full=True) == 0


def test_a_single_file_can_be_synchronous(env):
    _, ssd = env.add_node("ssd")
    write(env.root / "x" / "one.txt", "1", mtime=1_000_000)
    write(env.root / "x" / "two.txt", "1", mtime=1_000_000)
    write(ssd / "x" / "one.txt", "1", mtime=1_000_000)
    write(ssd / "x" / "two.txt", "1", mtime=1_000_000)
    env.scan()
    priority.set_priority(env.conn, "/x/one.txt", priority.SYNCHRONOUS)
    write(env.root / "x" / "one.txt", "2", mtime=2_000_000)
    write(env.root / "x" / "two.txt", "2", mtime=2_000_000)
    env.scan()
    synchronous.run(env.conn, env.cfg, full=True)
    run_jobs(env)
    assert (ssd / "x" / "one.txt").read_text() == "2"
    assert (ssd / "x" / "two.txt").read_text() == "1"          # only the marked file


def test_synchronous_directories_are_scanned_every_few_seconds(env):
    setup(env)
    from reifs.config import Config
    assert env.cfg.scan.seconds(priority.SYNCHRONOUS) == 5
    assert env.cfg.scan.seconds(priority.INFREQUENT) == 60 * 60
    prefs = priority.Prefs(priority.load(env.conn))
    node = env.conn.execute("SELECT id FROM nodes LIMIT 1").fetchone()[0]
    priority.record_scan(env.conn, node, {0}, time.time() - 6)
    assert 0 in priority.due_classes(env.conn, env.cfg, node, prefs)
    priority.record_scan(env.conn, node, {0}, time.time())
    assert 0 not in priority.due_classes(env.conn, env.cfg, node, prefs)


def test_a_file_the_application_deleted_before_it_was_copied_is_no_failure(env):
    """An instance application deletes (and later recreates) its own files: a transfer whose
    source is gone is dropped quietly, not retried and not reported as a failed job."""
    ssd = setup(env)
    write(env.root / "live" / "tmp.dat", "scratch", mtime=2_000_000)
    env.scan()
    assert synchronous.run(env.conn, env.cfg) == 1
    (env.root / "live" / "tmp.dat").unlink()                   # gone before the transfer
    run_jobs(env)
    job = env.conn.execute("SELECT * FROM jobs ORDER BY id DESC").fetchone()
    assert job["status"] == "done" and job["hidden"] == 1      # not failed, still not listed
    item = env.conn.execute("SELECT state, message, attempts FROM job_items"
                            " WHERE vpath = '/live/tmp.dat'").fetchone()
    assert item["state"] == "skipped" and item["message"].startswith(jobs.DROPPED)
    assert item["attempts"] == 0
    assert not (ssd / "live" / "tmp.dat").exists()


def test_an_ordinary_job_still_reports_a_vanished_source(env):
    env.add_node("ssd")
    write(env.root / "docs" / "a.txt", "a", mtime=1_000_000)
    env.scan()
    jobs.create_transfer_job(env.conn, ["/docs/a.txt"], None, "ssd")
    (env.root / "docs" / "a.txt").unlink()
    run_jobs(env)
    item = env.conn.execute("SELECT state, message FROM job_items WHERE vpath = '/docs/a.txt'"
                            ).fetchone()
    assert item["state"] == "pending" and "source missing" in item["message"]   # will retry
    assert not item["message"].startswith(jobs.DROPPED)


def test_an_application_deleting_or_renaming_its_files_raises_no_question(env):
    ssd = setup(env)
    write(env.root / "live" / "keep.txt", "k", mtime=1_000_000)
    write(ssd / "live" / "keep.txt", "k", mtime=1_000_000)
    env.scan()
    (env.root / "live" / "a.txt").unlink()                     # deleted
    (env.root / "live" / "keep.txt").rename(env.root / "live" / "kept.txt")   # renamed
    env.scan()
    assert env.decisions("missing") == []
    assert env.decisions("rename") == []
    copy = env.conn.execute("SELECT c.state FROM copies c JOIN vfiles f ON f.id = c.file_id"
                            " WHERE f.vpath = '/live/a.txt' AND c.node_id = ("
                            "SELECT id FROM nodes WHERE kind = 'server')").fetchone()
    assert copy["state"] == "missing"                           # the index still knows it is gone
