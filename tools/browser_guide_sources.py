"""Recreate the offline originals for the reviewed browser guides. Never used by the server."""

import argparse
import csv
import io
import json
import tarfile
from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
GUIDES = ROOT / "app/interaction/computer_use/guides"
LOCK = Path(__file__).with_suffix(".tsv")
REVISIONS = {
    "browser-harness": "7e378be413d4d16eefd72b7592453b8d5cafea17",
    "ui-harness": "fcb0b1820c876b264834bea36d5fb8b81c240ece",
}
DIRECTORY = "agent-workspace/domain-skills"


def read_repo(repo, commit, cache):
    if cache:
        data = (cache / f"{repo}.tgz").read_bytes()
    else:
        url = f"https://codeload.github.com/browser-use/{repo}/tar.gz/{commit}"
        with urlopen(url, timeout=60) as response:
            data = response.read()
    root = f"{repo}-{commit}/"
    prefix = root + DIRECTORY + "/"
    documents = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        license_text = archive.extractfile(root + "LICENSE").read()
        if license_text != (GUIDES / "LICENSE.browser-use").read_bytes():
            raise ValueError(f"Review license change in {repo}")
        for member in archive:
            if not (
                member.isfile() and member.name.startswith(prefix) and member.name.endswith(".md")
            ):
                continue
            key = member.name[len(prefix) : -3]
            if key in documents or len(key.split("/")) != 2 or ".." in key or "\\" in key:
                raise ValueError(f"Unexpected guide path in {repo}")
            documents[key] = archive.extractfile(member).read()
    return documents


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, help="Directory of pinned <repo>.tgz archives")
    args = parser.parse_args()
    sources = {repo: read_repo(repo, rev, args.cache) for repo, rev in REVISIONS.items()}
    with LOCK.open(encoding="utf-8") as rows:
        expected = {row.pop("id"): row for row in csv.DictReader(rows, delimiter="\t")}
    with (GUIDES / "overseas.tsv").open(encoding="utf-8") as rows:
        reviewed = {row["id"] for row in csv.DictReader(rows, delimiter="\t")}
    if reviewed != expected.keys() or reviewed != set().union(*sources.values()):
        raise ValueError("Review additions and removals before changing the guide index")

    catalog = {}
    originals = {}
    for key, hashes in expected.items():
        versions = {}
        for repo, docs in sources.items():
            body = docs.get(key)
            digest = sha256(body).hexdigest() if body is not None else "-"
            if hashes[repo] != digest:
                raise ValueError(f"Review source change in {repo}/{key}")
            if body is None:
                continue
            path = versions.setdefault(digest, f"archive/{repo}/{key}.md")
            originals[path] = body
            url = (
                f"https://github.com/browser-use/{repo}/blob/{REVISIONS[repo]}/{DIRECTORY}/{key}.md"
            )
            catalog.setdefault(key, []).append({"file": path, "sha256": digest, "url": url})

    output = ROOT / "artifacts/browser-guide-sources.zip"
    output.parent.mkdir(exist_ok=True)
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for path, body in originals.items():
            archive.writestr(path, body)
        archive.writestr("catalog.json", json.dumps(catalog, indent=2, ensure_ascii=False))
        archive.write(GUIDES / "LICENSE.browser-use", "LICENSE.browser-use")
        for name in ("overseas.tsv", "korea.tsv"):
            archive.write(GUIDES / name, name)
    print(f"{len(catalog)} guides, {len(originals)} versions in {output}")


if __name__ == "__main__":
    main()
