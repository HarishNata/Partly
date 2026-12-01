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
