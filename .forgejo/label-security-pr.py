"""Attach the OSV report and label to the security pull request in Forgejo."""

import json
import os
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

LABEL = "[security]"
REPOSITORY = os.environ["FORGEJO_REPOSITORY"]
SERVER = os.environ.get("UPDATECLI_FORGEJO_URL") or os.environ["FORGEJO_SERVER_URL"]
BASE = os.environ.get("UPDATECLI_BASE_BRANCH") or "main"


def request(path, method="GET", data=None):
    req = Request(
        f"{SERVER.rstrip('/')}/api/v1/repos/{REPOSITORY}/{path}",
        data=json.dumps(data).encode() if data is not None else None,
        headers={
            "Authorization": f"token {os.environ['UPDATECLI_GITEA_TOKEN']}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urlopen(req, timeout=30) as response:
            return json.load(response), int(response.headers.get("X-Total-Count", "0"))
    except HTTPError as error:
        if error.code == 403 and path.split("?", 1)[0].endswith("labels"):
            raise SystemExit(
                f"Forgejo denied {method} {path} (HTTP 403). "
                "Check that UPDATECLI_FORGEJO_TOKEN has both write:repository and "
                "write:issue scopes and that its account has write access to pull requests."
            ) from None
        raise


def entries(path, **filters):
    page = 1
    while True:
        query = urlencode(dict(filters, page=page, limit=50))
        items, total = request(f"{path}?{query}")
        yield from items
        if not items or (total and page * 50 >= total):
            return
        page += 1


def main():
    pulls = [
        pull
        for pull in entries("pulls", state="open", base=BASE)
        if pull["head"]["ref"].startswith("updatecli-security_")
        and (pull["head"]["repo"] or {}).get("full_name") == REPOSITORY
    ]
    if len(pulls) != 1:
        raise RuntimeError(
            f"Expected one open security pull request targeting {BASE}; got {len(pulls)}"
        )

    pull = pulls[0]
    number = pull["number"]
    report = Path(os.environ["UPDATECLI_SECURITY_REPORT"]).read_text()
    body = "## OSV advisories addressed\n\n" + report
    if pull["body"] != body:
        request(f"pulls/{number}", "PATCH", {"body": body})

    if not any(label["name"] == LABEL for label in pull["labels"]):
        label = next((label for label in entries("labels") if label["name"] == LABEL), None)
        if label is None:
            label, _ = request("labels", "POST", {"name": LABEL, "color": "d73a4a"})
        request(f"issues/{number}/labels", "POST", {"labels": [label["id"]]})


if __name__ == "__main__":
    main()
