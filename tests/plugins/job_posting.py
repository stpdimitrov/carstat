"""A data type Carstat has never seen, added purely as a plugin: no core file changes."""

from typing import Any, ClassVar

from carstat.normalize.registry import BaseRecord, register
from carstat.normalize.sites import site_mapping


@register
class JobPosting(BaseRecord):
    name = "job_posting"
    jsonld_types = ("JobPosting",)
    detect_keys = ("salary", "employer", "jobtitle")
    aliases: ClassVar[dict[str, tuple[str, ...]]] = BaseRecord.aliases | {
        "title": ("title", "jobtitle", "position"),
        "employer": ("employer", "company", "hiringorganization"),
        "salary": ("salary", "basesalary", "pay"),
    }

    employer: str | None = None
    salary: str | None = None


@site_mapping("jobs.example", "job_posting")
def _jobs_example(row: dict[str, Any]) -> dict[str, Any]:
    return {"position": row.get("role"), "company": row.get("org"), "url": row.get("link"), "pay": row.get("comp")}
