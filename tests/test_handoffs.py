"""Night-shift handoff: one receiver per dossier, citations, receipt and invalidation."""
from service.errors import ServiceError
from tests.test_cycle import EvidenceCase


class HandoffTests(EvidenceCase):
    shelf = "reading-room"
    channel = "regional-print"
    specialist = "harbor-editor"   # Knows the old-harbor material, leaves after two hours.
    generalist = "local-editor"    # Covers the full shift but only knows the local edition.
    librarian = "night-librarian"

    def register(self, actor, scopes, expires, expected_epoch=0):
        self.call("register-audience", {
            "shelf": self.shelf, "actor": actor, "expected_epoch": expected_epoch,
            "expires": expires, "role": "editor", "channels": [self.channel],
            "scopes": scopes, "sponsor": "none"})

    def seed_roster(self):
        self.seed()  # clock=10, morning-edition generation 1 with two `published` bulletins.
        self.register(self.librarian, ["published", "metro-print", "local-print"], 100)
        # Two-hour window: specialist expires at clock 20, generalist stays to 90.
        # Scopes are mutually exclusive so metro/published work is outside the
        # generalist's current permissions.
        self.register(self.specialist, ["published", "metro-print"], 20)
        self.register(self.generalist, ["local-print"], 90)

    def metro_dossier(self, document="bulletin-metro", negative="N48-99", file_id="dossier-metro"):
        row = self.sample["initial"]["rows"][0]
        metro = {"operation": "upsert", "scope": "metro-print", "starts": 10, "until": 100,
                 "document": document,
                 "record": row["record"] | {"negative": negative,
                                            "heading": f"都市版底片 {negative} 授权札记"}}
        self.patch(f"edition-{document}", [metro])
        query = self.sample["request"]["query"] | {"negative": negative}
        result = self.action("open", {
            "shelf": self.shelf, "actor": self.librarian, "channel": self.channel,
            "file": file_id, "query": query})
        self.assertTrue(result["decision"]["issuable"])
        return file_id

    def open_dossiers(self):
        self.open_file()  # counter-question-12 (published)
        self.action("open", {
            "shelf": self.shelf, "actor": self.librarian, "channel": self.channel,
            "file": "dossier-two", "query": self.sample["request"]["query"]})
        metro = self.metro_dossier()
        return ["counter-question-12", "dossier-two", metro]

    def handoff(self, dossiers, shift="night-1"):
        return self.call("open-night-handoff", {
            "shift": shift, "shelf": self.shelf, "librarian": self.librarian,
            "channel": self.channel, "dossiers": dossiers,
            "editors": [self.specialist, self.generalist]})

    def selected(self, result):
        return next(plan for plan in result["plans"] if plan["selected"])

    def test_assigned_dossier_keeps_one_receiver_and_receipt_carries_citation(self):
        self.seed_roster()
        dossiers = self.open_dossiers()
        result = self.handoff(dossiers)
        self.assertEqual(len(result["receipt"]), 64)
        lines = self.selected(result)["dossiers"]
        # A dossier is never split: exactly one binding line per dossier.
        self.assertEqual(len(lines), len(dossiers))
        self.assertEqual({line["dossier"] for line in lines}, set(dossiers))
        assigned = [line for line in lines if line["status"] == "assigned"]
        for line in assigned:
            self.assertIsInstance(line["editor"], str)
            self.assertTrue(line["citation"]["reference"])
        # The two published dossiers fit the specialist's two slots.
        self.assertEqual(
            {line["dossier"] for line in assigned}, {"counter-question-12", "dossier-two"})
        self.assertTrue(all(line["editor"] == self.specialist for line in assigned))

    def test_both_schedules_keep_their_own_cost_record(self):
        self.seed_roster()
        dossiers = self.open_dossiers()
        result = self.handoff(dossiers)
        plans = {plan["plan"]: plan for plan in result["plans"]}
        self.assertEqual(set(plans), {"knowledge_first", "coverage_first"})
        knowledge, coverage = plans["knowledge_first"], plans["coverage_first"]
        # The specialist fills both slots first under knowledge_first; the third
        # dossier then has no eligible receiver because the generalist lacks scope.
        self.assertEqual(knowledge["cost"]["slots_left"][self.specialist], 0)
        self.assertEqual(knowledge["cost"]["refused"], 1)
        # Coverage-first tries the long-staying generalist first, but they cannot
        # read any of these scopes, so every dossier falls back or is refused.
        coverage_refused = {line["dossier"]: line["reason"]
                            for line in coverage["dossiers"] if line["status"] == "refused"}
        self.assertIn("outside_current_scope", coverage_refused.values())
        # Knowledge-first delivers more, so it is the binding arrangement.
        self.assertGreaterEqual(knowledge["cost"]["delivered"], coverage["cost"]["delivered"])
        self.assertEqual(result["selected_plan"], "knowledge_first")

    def test_out_of_scope_citation_is_refused_not_delivered(self):
        self.seed_roster()
        metro = self.metro_dossier()
        result = self.handoff([metro])
        coverage = next(plan for plan in result["plans"] if plan["plan"] == "coverage_first")
        line = coverage["dossiers"][0]
        self.assertEqual(line["status"], "refused")
        self.assertEqual(line["reason"], "outside_current_scope")
        self.assertIsNone(line["citation"])

    def test_retry_same_shift_returns_same_receipt_and_receiver(self):
        self.seed_roster()
        dossiers = self.open_dossiers()
        first = self.handoff(dossiers)
        before = {line["dossier"]: line["editor"] for line in self.selected(first)["dossiers"]}
        # Revoke the specialist after the handoff: a retry must not redirect work.
        self.call("revoke-audience", {"shelf": self.shelf, "actor": self.specialist,
                                      "expected_epoch": 1})
        third = self.handoff(dossiers)
        after = {line["dossier"]: line["editor"] for line in self.selected(third)["dossiers"]}
        self.assertEqual(third["receipt"], first["receipt"])
        self.assertEqual(third["selected_plan"], first["selected_plan"])
        self.assertEqual(after, before)
        with self.app.storage.connection() as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM handoff_shifts WHERE id=?", ("night-1",)).fetchone()[0], 1)

    def test_same_shift_with_different_input_is_conflict(self):
        self.seed_roster()
        dossiers = self.open_dossiers()
        self.handoff(dossiers)
        self.expect_error("open-night-handoff", {
            "shift": "night-1", "shelf": self.shelf, "librarian": "other-librarian",
            "channel": self.channel, "dossiers": dossiers,
            "editors": [self.specialist, self.generalist]}, 409, "shift_conflict")

    def test_permission_revocation_invalidates_binding_assignment(self):
        self.seed_roster()
        dossiers = self.open_dossiers()
        result = self.handoff(dossiers)
        inspect = self.call("inspect-night-handoff",
                            {"shift": result["shift"], "shelf": self.shelf})
        self.assertTrue(inspect["valid"], inspect)
        self.call("revoke-audience", {"shelf": self.shelf, "actor": self.specialist,
                                      "expected_epoch": 1})
        inspect = self.call("inspect-night-handoff",
                            {"shift": result["shift"], "shelf": self.shelf})
        self.assertFalse(inspect["valid"])
        reasons = {item["dossier"]: item["reason"] for item in inspect["invalid_dossiers"]}
        affected = [line["dossier"] for line in self.selected(result)["dossiers"]
                    if line["editor"] == self.specialist]
        self.assertTrue(affected)
        for dossier in affected:
            self.assertEqual(reasons[dossier], "profile_unavailable")

    def test_evidence_change_invalidates_binding_assignment(self):
        self.seed_roster()
        self.open_file()
        result = self.handoff(["counter-question-12"])
        self.patch("withdrawal-edition", [self.sample["revised"]["rows"][0]])
        inspect = self.call("inspect-night-handoff",
                            {"shift": result["shift"], "shelf": self.shelf})
        self.assertFalse(inspect["valid"])
        self.assertEqual(inspect["invalid_dossiers"][0]["reason"], "evidence_changed")

    def test_scope_narrowing_is_detected_on_recheck(self):
        self.seed_roster()
        metro = self.metro_dossier()
        result = self.handoff([metro])
        # The specialist holds the metro dossier; re-grant without metro-print.
        self.register(self.specialist, ["published"], 20, expected_epoch=1)
        inspect = self.call("inspect-night-handoff",
                            {"shift": result["shift"], "shelf": self.shelf})
        self.assertFalse(inspect["valid"])
        self.assertEqual(inspect["invalid_dossiers"][0]["reason"], "outside_current_scope")

    def test_refused_dossier_does_not_count_as_invalid_assignment(self):
        self.seed_roster()
        dossiers = self.open_dossiers()
        result = self.handoff(dossiers)
        inspect = self.call("inspect-night-handoff",
                            {"shift": result["shift"], "shelf": self.shelf})
        # The metro dossier was never assigned; only assigned lines can go stale,
        # so a fresh handoff inspects as valid while still listing the refusal.
        refused = [line for line in self.selected(result)["dossiers"]
                   if line["status"] == "refused"]
        self.assertTrue(refused)
        self.assertTrue(inspect["valid"], inspect)
        statuses = {item["dossier"]: item["status"] for item in inspect["dossiers"]}
        self.assertEqual(statuses["dossier-metro"], "refused")

    def test_unknown_dossier_and_unknown_shift_are_structured_errors(self):
        self.seed_roster()
        with self.assertRaises(ServiceError) as caught:
            self.handoff(["missing-dossier"])
        self.assertEqual(caught.exception.code, "dossier_unknown")
        self.expect_error("inspect-night-handoff",
                          {"shift": "no-such-shift", "shelf": self.shelf}, 404, "shift_unknown")

    def test_capacity_is_two_per_editor(self):
        self.seed_roster()
        dossiers = self.open_dossiers()
        result = self.handoff(dossiers)
        self.assertEqual(result["capacity_per_editor"], 2)
        for plan in result["plans"]:
            for spare in plan["cost"]["slots_left"].values():
                self.assertGreaterEqual(spare, 0)
                self.assertLessEqual(2 - spare, 2)
