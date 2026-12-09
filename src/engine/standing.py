"""Owner-reviewed scout record. Only the explicit handoff enters a drafting prompt."""

from datetime import date
import json
import re
from urllib.parse import urlsplit

from model_config import PipelineError


def fields(record, required, optional=()):
    if not isinstance(record, dict) or not set(required) <= record.keys() <= set(required) | set(optional):
        raise ValueError(f"expected fields {required} with optional {optional}")


def line(value):
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError("expected nonempty single-line text")


def url(value):
    line(value)
    if not re.fullmatch(r"https?://[^/\s<>]+[^\s<>]*", value) or not urlsplit(value).hostname:
        raise ValueError("expected HTTP(S) evidence URL")


def dated(value):
    line(value)
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("expected YYYY-MM-DD date")


def rows(record, field):
    value = record[field]
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array")
    return value


class Standing:
    def __init__(self, record, root):
        fields(record, ("version", "root", "searches", "accounts", "treatment"), ("approved_status",))
        if type(record["version"]) != int or record["version"] != 1 or record["root"] != root:
            raise ValueError(f"expected standing report v1 for {root}")
        self.treatment = record["treatment"]
        if self.treatment not in ("private study", "method example", "uncovered step"):
            raise ValueError("unknown treatment of prior accounts")
        searches = rows(record, "searches")
        for search in searches:
            fields(search, ("date", "query", "outcome"))
            dated(search["date"])
            line(search["query"])
            if search["outcome"] not in ("completed", "failed"):
                raise ValueError("unknown search outcome")
        self.accounts = rows(record, "accounts")
        for account in self.accounts:
            fields(account, ("title", "url", "author_or_system", "scope", "extent", "access", "authorship"))
            for key in ("title", "author_or_system", "scope"):
                line(account[key])
            url(account["url"])
            if (account["extent"] not in ("full", "partial")
                    or account["access"] not in ("public", "private")
                    or account["authorship"] not in ("human", "AI", "mixed", "unknown")):
                raise ValueError("invalid extent, access or authorship")
        self.status = record.get("approved_status")
        if "approved_status" in record:
            fields(self.status, ("date", "statement", "evidence_url"))
            dated(self.status["date"])
            line(self.status["statement"])
            url(self.status["evidence_url"])
        if self.accounts:
            self.prior_explanation = "full" if any(a["extent"] == "full" for a in self.accounts) else "partial"
        elif searches and all(s["outcome"] == "completed" for s in searches):
            self.prior_explanation = "none found in the recorded searches"
        else:
            self.prior_explanation = "unknown"

    @classmethod
    def load(cls, path, root):
        try:
            return cls(json.loads(path.read_text(encoding="utf-8")), root)
        except (OSError, ValueError) as error:
            raise PipelineError(f"standing_report {path}: {error}") from error

    def handoff(self):
        message = (f"Requested treatment: {self.treatment}. Prior accounts are credited separately after drafting. "
                   "Do not infer novelty or absence of an explanation from the search.")
        if self.prior_explanation == "unknown":
            message += " Prior explanation is unknown."
        if self.status:
            message += f" Owner-approved status ({self.status['date']}): {self.status['statement']}"
        return message

    def check_writer_text(self, content, source):
        for account in self.accounts:
            if any(account[key].encode("utf-8") in content for key in ("title", "url")):
                raise PipelineError(f"writer: prior account in {source}; edit the blind input before drafting")

    def search_exclusions(self):
        # Exclude the accounts themselves, without blocking an entire journal or archive.
        return "\n".join(a["url"] for a in self.accounts)
