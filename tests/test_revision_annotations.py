"""Historical annotation reads: each revision sees the text of its own time."""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import db
from app.domain import normalize_score
from app.main import app

MEASURES = [{"id": f"m{i}", "label": str(i)} for i in range(1, 11)]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("REHEARSAL_DB", str(tmp_path / "history.db"))
    monkeypatch.setenv("REHEARSAL_SEED_DEMO", "0")
    with TestClient(app) as c:
        yield c


def score(sections):
    return {"title": "历史批注测试", "measures": MEASURES, "sections": sections}


def create(client, inner_passes=3):
    r = client.post("/scores", json=score([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m6",
         "passes": inner_passes},
    ]))
    assert r.status_code == 201, r.text
    return r.json()["score_id"]


def rescore(client, sid, inner_passes=3):
    r = client.put(f"/scores/{sid}", json=score([
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2},
        {"number": 2, "start_measure": "m4", "end_measure": "m6",
         "passes": inner_passes},
    ]))
    assert r.status_code == 200, r.text
    return r.json()


def step_at(client, sid, revision, measure_id, passes, include=False):
    params = {"revision": revision}
    if include:
        params["include_annotations"] = True
    r = client.get(f"/scores/{sid}/performance", params=params)
    assert r.status_code == 200, r.text
    steps = [
        s for s in r.json()["steps"]
        if s["measure_id"] == measure_id and s["passes"] == passes
    ]
    assert len(steps) == 1
    return steps[0]


def annotate(client, sid, occurrence_id, text):
    r = client.post(f"/scores/{sid}/annotations", json={
        "annotations": [{"occurrence_id": occurrence_id, "text": text}],
    })
    assert r.status_code == 201, r.text
    assert r.json()["accepted_count"] == 1


def old_annotations(client, sid, revision):
    r = client.get(f"/scores/{sid}/annotations", params={"revision": revision})
    assert r.status_code == 200, r.text
    return r.json()


def texts(payload):
    return sorted(a["text"] for a in payload["annotations"])


OUTER2 = [{"number": 1, "pass": 2}]
INNER3 = [{"number": 1, "pass": 2}, {"number": 2, "pass": 3}]


def test_old_revision_keeps_text_before_later_edit(client):
    sid = create(client, inner_passes=3)
    # m7 / outer pass 2 survives shrinking the inner section 3 -> 2, so the
    # annotation stays live and can be edited afterwards.
    step = step_at(client, sid, 1, "m7", OUTER2)
    annotate(client, sid, step["occurrence_id"], "初稿：铜管收住")

    kept = rescore(client, sid, inner_passes=2)
    assert [a["text"] for a in kept["kept_annotations"]] == ["初稿：铜管收住"]
    annotate(client, sid, step["occurrence_id"], "定稿：弦乐收住")

    # Revision 1 shows the text as originally written.
    assert texts(old_annotations(client, sid, 1)) == ["初稿：铜管收住"]
    # Revision 2 (current) shows the updated text.
    current = client.get(f"/scores/{sid}/annotations").json()
    assert texts(current) == ["定稿：弦乐收住"]
    assert current["revision"] == 2
    assert current["is_current"] is True
    # Asking for revision 2 explicitly also yields the newest text.
    assert texts(old_annotations(client, sid, 2)) == ["定稿：弦乐收住"]

    # Move on to revision 3 with another score edit, so revision 2 is now an
    # old revision read through history.  It must still show the text as it
    # stood at revision 2, while revision 1 keeps the original wording.
    rescore(client, sid, inner_passes=1)
    assert texts(old_annotations(client, sid, 1)) == ["初稿：铜管收住"]
    assert texts(old_annotations(client, sid, 2)) == ["定稿：弦乐收住"]
    assert texts(old_annotations(client, sid, 3)) == ["定稿：弦乐收住"]


def test_later_added_annotation_does_not_leak_into_old_revision(client):
    sid = create(client, inner_passes=3)
    first = step_at(client, sid, 1, "m1", [])
    annotate(client, sid, first["occurrence_id"], "开头")

    rescore(client, sid, inner_passes=2)
    later = step_at(client, sid, 2, "m9", OUTER2)
    annotate(client, sid, later["occurrence_id"], "后来新增")

    assert texts(old_annotations(client, sid, 1)) == ["开头"]
    assert texts(old_annotations(client, sid, 2)) == sorted(["开头", "后来新增"])

    old_perf = step_at(client, sid, 1, "m9", OUTER2, include=True)
    assert old_perf["annotations"] == []
    new_perf = step_at(client, sid, 2, "m9", OUTER2, include=True)
    assert [a["text"] for a in new_perf["annotations"]] == ["后来新增"]


def test_removed_annotation_stays_readable_in_its_old_revision(client):
    sid = create(client, inner_passes=3)
    step = step_at(client, sid, 1, "m5", INNER3)
    annotate(client, sid, step["occurrence_id"], "仅内层第三遍")

    # inner 3 -> 2 removes the occurrence and moves the annotation to the ledger.
    removed = rescore(client, sid, inner_passes=2)
    assert [a["text"] for a in removed["removed_annotations"]] == ["仅内层第三遍"]
    # Restore inner to 3: occurrence returns, annotation must NOT reattach.
    rescore(client, sid, inner_passes=3)
    # A further edit makes revision 3 an old, non-current revision.
    rescore(client, sid, inner_passes=2)

    # Revision 1 still shows the annotation on the occurrence it belonged to.
    rev1 = old_annotations(client, sid, 1)
    assert texts(rev1) == ["仅内层第三遍"]
    assert rev1["annotations"][0]["occurrence"] is not None
    assert rev1["annotations"][0]["occurrence"]["passes"] == INNER3
    rev1_perf = step_at(client, sid, 1, "m5", INNER3, include=True)
    assert [a["text"] for a in rev1_perf["annotations"]] == ["仅内层第三遍"]

    # From the removal revision onwards it is gone, even after the occurrence
    # comes back (revision 2 hides it, revision 3 re-created the occurrence but
    # the annotation is not re-attached, revision 4 is current).
    assert texts(old_annotations(client, sid, 2)) == []
    assert texts(old_annotations(client, sid, 3)) == []
    assert texts(old_annotations(client, sid, 4)) == []
    assert texts(client.get(f"/scores/{sid}/annotations").json()) == []


def test_old_order_submission_is_stamped_with_write_time_revision(client):
    sid = create(client, inner_passes=3)
    rescore(client, sid, inner_passes=2)
    first = step_at(client, sid, 1, "m1", [])
    # Conductor submits against the old ordering while the score is at rev 2.
    r = client.post(f"/scores/{sid}/annotations", json={
        "base_revision": 1,
        "annotations": [{"occurrence_id": first["occurrence_id"], "text": "旧谱提交"}],
    })
    assert r.status_code == 201, r.text
    assert r.json()["applied_revision"] == 2
    # It appears in revision 2, not in revision 1 where it did not yet exist.
    assert texts(old_annotations(client, sid, 1)) == []
    assert texts(old_annotations(client, sid, 2)) == ["旧谱提交"]


def test_unknown_revision_annotations_404(client):
    sid = create(client)
    r = client.get(f"/scores/{sid}/annotations", params={"revision": 99})
    assert r.status_code == 404


def test_demo_seed_shows_original_text_and_removed_annotation_in_revision_1(client):
    r = client.post("/demo/reset")
    assert r.status_code == 201, r.text
    sid = r.json()["score_id"]

    rev1 = old_annotations(client, sid, 1)
    assert texts(rev1) == sorted(["开头轻一点", "内层第三遍：铜管收住", "A 段第二遍进入"])
    assert rev1["is_current"] is False

    rev2 = old_annotations(client, sid, 2)
    assert texts(rev2) == sorted(["开头再轻一点（修订）", "A 段第二遍进入"])
    assert rev2["is_current"] is True

    # The removed annotation is gone from the current revision but its old
    # revision still carries it on the occurrence it belonged to.
    assert "内层第三遍：铜管收住" not in texts(rev2)
    performance = step_at(client, sid, 1, "m5", INNER3, include=True)
    assert [a["text"] for a in performance["annotations"]] == ["内层第三遍：铜管收住"]


def test_legacy_database_gets_history_backfilled(tmp_path):
    """A database created before ``annotation_versions`` existed still reads
    old revisions after the first start."""

    path = tmp_path / "legacy.db"
    stamp = "2026-01-01T00:00:00.000Z"
    conn = db.connect(path)
    conn.executescript(db.SCHEMA)
    conn.execute("DROP TABLE annotation_versions")
    conn.execute("INSERT INTO scores VALUES ('s1','t',2,?,?)", (stamp, stamp))
    v1 = normalize_score("t", [{"id": f"m{i}"} for i in range(1, 11)], [
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 2}])
    v2 = normalize_score("t", [{"id": f"m{i}"} for i in range(1, 11)], [
        {"number": 1, "start_measure": "m2", "end_measure": "m9", "passes": 3}])
    for rev, definition in ((1, v1), (2, v2)):
        conn.execute(
            "INSERT INTO revisions VALUES ('s1', ?, 't', ?, ?)",
            (rev, json.dumps(definition.definition()), stamp),
        )
    # Added at revision 2, never edited.
    conn.execute(
        "INSERT INTO annotations VALUES ('a1','s1','[\"m1\",[]]','m1','后来加的',"
        "NULL,2,?,?)", (stamp, stamp),
    )
    # Created at revision 1 but edited before history existed.
    conn.execute(
        "INSERT INTO annotations VALUES ('a2','s1','[\"m9\",[[1,1]]]','m9',"
        "'新版文字',NULL,1,?,?)", (stamp, "2026-01-02T00:00:00.000Z"),
    )
    # Removed by the edit that produced revision 2.
    conn.execute(
        "INSERT INTO removed_annotations VALUES ('r1','s1','a3',"
        "'[\"m5\",[[1,2]]]','m5','删掉的',2,'occurrence_removed',?)", (stamp,),
    )
    conn.close()

    db._initialized.discard(str(path.resolve()))
    db.init_db(path)
    rev1 = db.get_annotations(path, "s1", revision=1)
    rev2 = db.get_annotations(path, "s1", revision=2)
    assert [a["text"] for a in rev1["annotations"]] == ["删掉的"]
    assert rev1["annotations"][0]["occurrence_id"] == '["m5",[[1,2]]]'
    assert sorted(a["text"] for a in rev2["annotations"]) == ["后来加的", "新版文字"]
    performance = db.get_performance(path, "s1", revision=1, include_annotations=True)
    annotated = [(s["measure_id"], [a["text"] for a in s["annotations"]])
                 for s in performance["steps"] if s["annotations"]]
    assert annotated == [("m5", ["删掉的"])]
