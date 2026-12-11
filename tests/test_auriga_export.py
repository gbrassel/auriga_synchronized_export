import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import auriga_export as ae


def make_raw_iv(
    iv_id: int = 1001,
    start: str = "2026-12-15T08:00:00Z",
    end: str = "2026-12-15T10:00:00Z",
    module: str = "Mécanique du vol",
    activity_type: str = "Cours",
    rooms: list[str] | None = None,
    description: str = "",
    status: str = "Confirmé",
    is_exam: bool = False,
) -> dict:
    rooms = ["Amphi 2"] if rooms is None else rooms
    return {
        "id": iv_id,
        "startDateTime": start,
        "endDateTime": end,
        "description": description,
        "isExam": is_exam,
        "activityType": {"caption": {"fr": activity_type}},
        "interventionStatus": {"caption": {"fr": status}},
        "interventionPedagogicalUnits": [
            {"pedagogicalUnit": {"caption": {"fr": module}}}
        ],
        "interventionResources": [
            {"resource": {"isRoom": True, "caption": {"fr": r}}} for r in rooms
        ],
        "interventionInstructors": [
            {"person": {"currentFirstName": "jean", "currentLastName": "dupont"}}
        ],
        "interventionPopulations": [
            {"population": {"caption": {"fr": "3A Aero"}}}
        ],
    }


class TestIcsCompliance(unittest.TestCase):
    def test_escape_ics_text_handles_newlines_and_specials(self):
        raw = "Ligne 1\\test, avec; point-virgule\r\nLigne 2\nLigne 3"
        escaped = ae.escape_ics_text(raw)
        self.assertEqual(escaped, r"Ligne 1\\test\, avec\; point-virgule\nLigne 2\nLigne 3")
        self.assertNotIn("\n", escaped)
        self.assertNotIn("\r", escaped)

    def test_fold_ics_line_respects_75_utf8_bytes(self):
        line = "DESCRIPTION:" + ("Événement spécial aérodynamique — salle couplée, " * 5)
        folded = ae.fold_ics_line(line)
        segments = folded.split("\r\n")
        self.assertGreater(len(segments), 1)
        for idx, seg in enumerate(segments):
            self.assertLessEqual(len(seg.encode("utf-8")), 75)
            if idx > 0:
                self.assertTrue(seg.startswith(" "))
        unfolded = segments[0] + "".join(s[1:] for s in segments[1:])
        self.assertEqual(unfolded, line)

    def test_normalise_and_build_ics_no_double_cancelled_and_valid_crlf(self):
        raw = make_raw_iv(
            iv_id=42,
            description="Première info\nDeuxième ligne, importante; à lire",
            status="Annulé",
        )
        ev = ae.normalise(raw)
        self.assertEqual(ev["title"].count("[ANNULÉ]"), 1)

        now = dt.datetime(2026, 12, 11, 13, 0, tzinfo=dt.timezone.utc)
        state, _ = ae.compute_diff(None, [ev], now)
        ics = ae.build_ics(list(state["events"].values()))

        self.assertIn("METHOD:PUBLISH\r\n", ics)
        self.assertIn("STATUS:CANCELLED\r\n", ics)
        self.assertIn("SEQUENCE:0\r\n", ics)
        self.assertNotIn("[ANNULÉ] [ANNULÉ]", ics)
        self.assertNotIn("\r\r\n", ics)
        # Vérifie que chaque ligne du .ics respecte <= 75 octets UTF-8
        for line in ics.rstrip("\r\n").split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75)
        # Vérifie qu'un saut de ligne brut dans description ne casse pas le VEVENT
        self.assertIn(r"Première info\nDeuxième ligne", ics.replace("\r\n ", ""))


class TestDiffEngineAndPersistence(unittest.TestCase):
    def test_init_idempotency_and_room_change_sequence_increment(self):
        t0 = dt.datetime(2026, 12, 11, 10, 0, tzinfo=dt.timezone.utc)
        t1 = dt.datetime(2026, 12, 11, 12, 0, tzinfo=dt.timezone.utc)
        t2 = dt.datetime(2026, 12, 11, 14, 0, tzinfo=dt.timezone.utc)

        ev_v1 = ae.normalise(make_raw_iv(iv_id=101, rooms=["Amphi 2"]))
        state0, diff0 = ae.compute_diff(None, [ev_v1], t0)
        self.assertTrue(diff0["is_initial"])
        self.assertFalse(diff0["has_changes"])
        self.assertEqual(state0["events"]["101"]["sequence"], 0)
        ics0 = ae.build_ics(list(state0["events"].values()))

        # Run suivant identique : aucun changement, SEQUENCE intact, ICS identique au byte près
        state1, diff1 = ae.compute_diff(state0, [ev_v1], t1)
        self.assertFalse(diff1["is_initial"])
        self.assertFalse(diff1["has_changes"])
        self.assertEqual(state1["events"]["101"]["sequence"], 0)
        self.assertEqual(state1["events"]["101"]["last_modified"], state0["events"]["101"]["last_modified"])
        ics1 = ae.build_ics(list(state1["events"].values()))
        self.assertEqual(ics0, ics1)

        # Changement de salle : SEQUENCE 0 -> 1, LAST-MODIFIED mis à jour
        ev_v2 = ae.normalise(make_raw_iv(iv_id=101, rooms=["Salle 104"]))
        state2, diff2 = ae.compute_diff(state1, [ev_v2], t2)
        self.assertTrue(diff2["has_changes"])
        self.assertEqual(diff2["counts"]["modified"], 1)
        self.assertEqual(state2["events"]["101"]["sequence"], 1)
        self.assertEqual(diff2["modified"][0]["old_sequence"], 0)
        self.assertEqual(diff2["modified"][0]["new_sequence"], 1)
        self.assertEqual(
            diff2["modified"][0]["changes"]["rooms"],
            {"old": ["Amphi 2"], "new": ["Salle 104"]},
        )

    def test_detect_uid_replacement_same_run_and_cross_run(self):
        t0 = dt.datetime(2026, 12, 11, 10, 0, tzinfo=dt.timezone.utc)
        t1 = dt.datetime(2026, 12, 11, 12, 0, tzinfo=dt.timezone.utc)
        t2 = dt.datetime(2026, 12, 11, 14, 0, tzinfo=dt.timezone.utc)

        ev_a = ae.normalise(make_raw_iv(iv_id=200, rooms=["Amphi 1"]))
        ev_b = ae.normalise(
            make_raw_iv(
                iv_id=300,
                start="2026-12-16T08:00:00Z",
                end="2026-12-16T10:00:00Z",
                module="Propulsion",
                rooms=["Salle 12"],
            )
        )
        state0, _ = ae.compute_diff(None, [ev_a, ev_b], t0)

        # Run 1 : 200 est remplacé par 201 dans le même run (salle changée) ; 300 est supprimé
        ev_a_new = ae.normalise(make_raw_iv(iv_id=201, rooms=["Salle 205"]))
        state1, diff1 = ae.compute_diff(state0, [ev_a_new], t1)
        self.assertEqual(diff1["counts"]["uid_replacements"], 1)
        rep1 = diff1["uid_replacements"][0]
        self.assertEqual(rep1["source"], "same_run")
        self.assertEqual(rep1["old_uid"], "auriga-200@isae-supaero.fr")
        self.assertEqual(rep1["new_uid"], "auriga-201@isae-supaero.fr")
        self.assertIn("rooms", rep1["changes"])
        self.assertIn("300", state1["recently_removed"])

        # Run 2 : 301 réapparaît 2h plus tard sur le même créneau que 300 (détection cross_run)
        ev_b_new = ae.normalise(
            make_raw_iv(
                iv_id=301,
                start="2026-12-16T08:00:00Z",
                end="2026-12-16T10:00:00Z",
                module="Propulsion",
                rooms=["Salle 15"],
            )
        )
        state2, diff2 = ae.compute_diff(state1, [ev_a_new, ev_b_new], t2)
        self.assertEqual(diff2["counts"]["uid_replacements"], 1)
        rep2 = diff2["uid_replacements"][0]
        self.assertEqual(rep2["source"], "cross_run")
        self.assertEqual(rep2["old_uid"], "auriga-300@isae-supaero.fr")
        self.assertEqual(rep2["new_uid"], "auriga-301@isae-supaero.fr")
        self.assertNotIn("300", state2["recently_removed"])

    def test_changelog_history_and_notifications(self):
        t0 = dt.datetime(2026, 12, 11, 10, 0, tzinfo=dt.timezone.utc)
        t1 = dt.datetime(2026, 12, 11, 12, 0, tzinfo=dt.timezone.utc)

        ev1 = ae.normalise(make_raw_iv(iv_id=500, rooms=["Amphi A"]))
        ev2 = ae.normalise(make_raw_iv(iv_id=500, rooms=["Salle B12"]))

        state0, diff0 = ae.compute_diff(None, [ev1], t0)
        state1, diff1 = ae.compute_diff(state0, [ev2], t1)

        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            state_path = logs_dir / "state.json"
            changelog_path = logs_dir / "changelog.md"
            history_path = logs_dir / "history.jsonl"

            ae.save_state(state_path, state0)
            ae.prepend_changelog(changelog_path, ae.render_changelog_entry(diff0, "publié"))
            ae.append_history_jsonl(history_path, diff0, True)

            ae.save_state(state_path, state1)
            ae.prepend_changelog(changelog_path, ae.render_changelog_entry(diff1, "publié"))
            ae.append_history_jsonl(history_path, diff1, True)

            reloaded = ae.load_state(state_path)
            self.assertEqual(reloaded["events"]["500"]["sequence"], 1)

            changelog_text = changelog_path.read_text(encoding="utf-8")
            # L'entrée la plus récente apparaît avant l'initialisation
            self.assertLess(changelog_text.index("Salle B12"), changelog_text.index("Initialisation"))
            self.assertIn("SEQUENCE: 0 → 1", changelog_text)

            history_lines = history_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(history_lines), 2)
            second_record = json.loads(history_lines[1])
            self.assertEqual(second_record["counts"]["modified"], 1)

        discord = ae.build_discord_payload(diff1)
        self.assertEqual(len(discord["embeds"]), 1)
        self.assertIn("Salle B12", discord["embeds"][0]["description"])

        ntfy_headers, ntfy_body = ae.build_ntfy_request_parts(diff1)
        # Les en-têtes HTTP doivent être encodables en latin-1/ASCII
        for k, v in ntfy_headers.items():
            k.encode("ascii")
            v.encode("latin-1")
        self.assertIn("Salle B12", ntfy_body.decode("utf-8"))

        summary = ae.render_step_summary(diff1, "publié")
        self.assertIn("Synchronisation Auriga", summary)
        self.assertIn("SEQUENCE: 0 → 1", summary)


if __name__ == "__main__":
    unittest.main()
