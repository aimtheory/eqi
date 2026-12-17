from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from eqi.sec_recon_inputs import Delivery, Rejected
from eqi.sec_submissions_inventory import Descriptor, decode_page, decode_root

FIXTURE = Path(__file__).with_name("fixtures") / "sec_submissions_old_page.json"
CIK = "0001234567"
ORIGIN = "https://data.sec.gov/submissions/"
ROOT = ORIGIN + f"CIK{CIK}.json"
NAME = f"CIK{CIK}-submissions-001.json"
NOW = datetime(2026, 4, 2, tzinfo=timezone.utc)


def _supplied(data: bytes, locator: str = ROOT) -> Delivery:
    return Delivery("obs", locator, NOW, data, len(data))


def test_exact_submissions_wire_shapes_and_pins() -> None:
    envelope = json.loads(FIXTURE.read_text(encoding="utf-8"))
    root_data, page_data, reread_data = (envelope[key] for key in ("root", "page", "reread"))
    root = decode_root(CIK, _supplied(root_data["payload"].encode()))
    assert (root.recent.sha, root.recent.size) == (root_data["sha256"], root_data["length"])
    assert root.descriptors == (Descriptor(NAME, 1, "2025-06-02", "2025-06-02"),)
    page = decode_page(CIK, root.descriptors[0], _supplied(page_data["payload"].encode(), ORIGIN + NAME))
    assert (page.sha, page.size, page.parsed) == (page_data["sha256"], page_data["length"], 1)
    assert [(m.accession, m.form, m.role, m.document, m.path) for m in page.members] == [
        ("0000000000-25-000009", "N-PX", "submissions_subject", "votes.htm", None),
    ]
    assert reread_data["payload"] == root_data["payload"]
    assert reread_data["observation_id"] != root_data["observation_id"]


@pytest.mark.parametrize(("old", "new", "reason"), [
    (b'"cik":', b'"cik":0,"cik":', "duplicate_json_key"),
    (b'"cik":', b'"unknown":NaN,"cik":', "nonfinite_json"),
    (b'"0001234567"', b'"0001234568"', "root_cik"),
    (b'"recent"', b'"not_recent"', "root_shape"),
    (b'"files"', b'"not_files"', "root_shape"),
    (b'"issuer.xml"', b'"issuer.xml","too-many"', "column_length"),
    (b'["issuer.xml"]', b'"issuer.xml"', "column_shape"),
    (b'"issuer.xml"', b'"../issuer.xml"', "primary_document"),
    (b'"filingCount":1', b'"filingCount":0', "descriptor_count"),
    (NAME.encode(), b"../" + NAME.encode(), "descriptor_name"),
    (NAME.encode(), b"https://example.invalid/" + NAME.encode(), "descriptor_name"),
    (NAME.encode(), b"CIK0001234567-submissions-%30%30%31.json", "descriptor_name"),
])
def test_strict_root_and_descriptor_rejections(old: bytes, new: bytes, reason: str) -> None:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))["root"]["payload"].encode()
    with pytest.raises(Rejected, match=reason):
        decode_root(CIK, _supplied(data.replace(old, new)))


def test_empty_root_requires_all_arrays_and_an_explicit_descriptor_array() -> None:
    data = b'{"cik":1234567,"filings":{"recent":{"accessionNumber":[],"filingDate":[],"form":[]},"files":[]}}'
    result = decode_root(CIK, _supplied(data))
    assert result.recent.members == result.descriptors == ()
    with pytest.raises(Rejected, match="column_shape"):
        decode_root(CIK, _supplied(data.replace(b'"form":[]', b'"other":[]')))


@pytest.mark.parametrize(("count", "first", "last", "reason"), [
    (2, "2025-06-02", "2025-06-02", "page_count"),
    (1, "2025-06-01", "2025-06-02", "page_window"),
])
def test_page_must_match_descriptor_count_and_both_endpoints(
    count: int, first: str, last: str, reason: str,
) -> None:
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))["page"]["payload"].encode()
    with pytest.raises(Rejected, match=reason):
        decode_page(CIK, Descriptor(NAME, count, first, last), _supplied(raw, ORIGIN + NAME))


def test_descriptor_and_combined_declared_row_limits() -> None:
    def root(counts: list[int], *, repeat: bool = False) -> Delivery:
        descriptors = [
            {"name": f"CIK{CIK}-submissions-{0 if repeat else i:03}.json", "filingCount": count,
             "filingFrom": "2025-01-01", "filingTo": "2025-01-01"}
            for i, count in enumerate(counts)
        ]
        body = {"cik": CIK, "filings": {
            "recent": {"accessionNumber": [], "filingDate": [], "form": []}, "files": descriptors,
        }}
        return _supplied(json.dumps(body).encode())

    assert len(decode_root(CIK, root([1] * 256)).descriptors) == 256
    assert sum(d.count for d in decode_root(CIK, root([100_000] * 10)).descriptors) == 1_000_000
    for counts, reason in (
        ([1] * 257, "descriptor_limit"), ([100_001], "descriptor_count"),
        ([100_000] * 10 + [1], "sweep_row_limit"),
    ):
        with pytest.raises(Rejected, match=reason):
            decode_root(CIK, root(counts))
    with pytest.raises(Rejected, match="duplicate_descriptor"):
        decode_root(CIK, root([1, 1], repeat=True))
