from partly.scheduler import build_scheduler
from partly.scrapers.registry import SCRAPERS


def test_queued_jobs_are_never_dropped_as_missed():
    # One worker + a ~40 min OSU crawl means later jobs start late; they must still run.
    sched = build_scheduler()
    jobs = {j.id: j for j in sched.get_jobs()}
    assert set(jobs) == set(SCRAPERS)
    for job in jobs.values():
        assert job.misfire_grace_time is None
        assert job.coalesce and job.max_instances == 1


def test_late_jobs_still_run_behind_a_long_one():
    """Behaviour, not just config: with one worker, a job queued behind a long one runs late."""
    import time
    from datetime import datetime, timedelta, timezone

    from apscheduler.executors.pool import ThreadPoolExecutor
    from apscheduler.schedulers.background import BackgroundScheduler

    import partly.scheduler as s

    ran = []
    real_job = s._job
    s._job = lambda name: (time.sleep(1.5) if name == "osu_offcampus" else None, ran.append(name))
    try:
        sched = s.build_scheduler()
        bg = BackgroundScheduler(timezone="UTC", executors={"default": ThreadPoolExecutor(1)})
        now = datetime.now(timezone.utc)
        for i, job in enumerate(sched.get_jobs()):
            bg.add_job(s._job, "date", args=job.args, run_date=now + timedelta(seconds=0.2 + 0.1 * i),
                       misfire_grace_time=job.misfire_grace_time, coalesce=job.coalesce)
        bg.start()
        deadline = time.time() + 6
        while len(ran) < 3 and time.time() < deadline:
            time.sleep(0.1)
        bg.shutdown()
    finally:
        s._job = real_job
    assert ran == ["osu_offcampus", "pella", "krg"]
