"""DB-free checks for the demo seed helpers (demo/reset_and_seed.py) and its dataset."""
import importlib.util
import json
import pathlib
from datetime import date
from email.parser import BytesParser
from email.policy import HTTP

DEMO = pathlib.Path(__file__).resolve().parents[2] / "demo"
_spec = importlib.util.spec_from_file_location("reset_and_seed", DEMO / "reset_and_seed.py")
seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed)


def test_multipart_parses_with_file_and_fields():
    body, ctype = seed.multipart({"force": "true"}, "log.csv", b"date,note\n2026-10-01,ok\n")
    msg = BytesParser(policy=HTTP).parsebytes(f"Content-Type: {ctype}\r\n\r\n".encode() + body)
    parts = {p.get_param("name", header="content-disposition"): p for p in msg.iter_parts()}
    assert parts["force"].get_content().strip() == "true"
    assert parts["file"].get_filename() == "log.csv"
    assert parts["file"].get_payload(decode=True) == b"date,note\n2026-10-01,ok\n"


def test_windows_are_relative_and_ordered():
    w = seed.windows([0, 2], ["08:00", "16:00"], today=date(2026, 10, 16))
    assert w == [{"start": "2026-10-16T08:00", "end": "2026-10-16T16:00"},
                 {"start": "2026-10-18T08:00", "end": "2026-10-18T16:00"}]
    assert all(x["start"] < x["end"] for x in w)


def test_local_guard():
    assert seed.is_local("postgresql://u:p@localhost:5435/db")
    assert seed.is_local("postgresql://u:p@127.0.0.1/db")
    assert not seed.is_local("postgresql://u:p@db.example.com/db")


def test_dataset_covers_the_demo():
    data = json.loads((DEMO / "demo_logs.json").read_text())
    logs = data["logs"]
    keys = {x["key"] for x in logs}
    assert {u["role"] for u in data["users"]} == {"admin", "manager", "engineer"}
    assert sum(1 for x in logs if x.get("decision")) == 1  # one human decision, the rest stay pending
    assert all(x["duplicate_of"] in keys for x in logs if "duplicate_of" in x)
    assert any(x.get("file", "").endswith(".csv") for x in logs)
    assert any(x.get("file", "").endswith(".txt") for x in logs)
    assert any("review" not in x for x in logs)  # some left for the live reviewer
    assert any(p["stock"] == 0 for p in data["parts"])  # forces a schedule conflict
