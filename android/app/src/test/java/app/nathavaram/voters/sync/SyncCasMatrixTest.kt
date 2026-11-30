package app.nathavaram.voters.sync

import app.nathavaram.voters.Fixtures
import app.nathavaram.voters.Fixtures.T2
import app.nathavaram.voters.Fixtures.T3
import app.nathavaram.voters.store.VoterEntity
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.junit.runners.Parameterized

/**
 * Table-driven matrix:
 * {approve, reject, cancel, hard-delete, refresh-as-reject, pull} ×
 * {no newer edit, newer edit before network, newer edit during network} ×
 * {server copy present, absent}.
 */
@RunWith(Parameterized::class)
class SyncCasMatrixTest(
    private val caseName: String,
    private val action: Action,
    private val editTiming: EditTiming,
    private val serverPresent: Boolean,
) {
    enum class Action { APPROVE, REJECT, CANCEL, HARD_DELETE, REFRESH, PULL }
    enum class EditTiming { NONE, BEFORE_NETWORK, DURING_NETWORK }

    @Test
    fun matrix() {
        when (action) {
            Action.PULL -> runPullCase()
            else -> runDecisionCase()
        }
    }

    private fun runDecisionCase() {
        val submittedRev = 4L
        val base = pendingRow(submittedRev = submittedRev, serverPresent = serverPresent)
        val (live, expected) = when (editTiming) {
            EditTiming.NONE -> base to submittedRev
            EditTiming.BEFORE_NETWORK -> base.copy(
                firstName = "NewerBefore",
                dirty = true,
                localRevision = submittedRev + 1,
            ) to submittedRev
            EditTiming.DURING_NETWORK -> {
                val captured = base.pendingSubmittedRevision ?: base.localRevision
                base.copy(
                    firstName = "NewerDuring",
                    dirty = true,
                    localRevision = captured + 1,
                ) to captured
            }
        }
        val status = when (action) {
            Action.APPROVE -> "approved"
            Action.REJECT, Action.REFRESH -> "rejected"
            Action.CANCEL -> "cancelled"
            Action.HARD_DELETE -> "cancelled"
            Action.PULL -> error("pull handled separately")
        }
        val note = when (action) {
            Action.HARD_DELETE -> SyncMerge.HARD_DELETE_CANCEL_NOTE
            Action.REJECT, Action.REFRESH -> "Nope"
            Action.CANCEL -> "Withdrawn"
            else -> null
        }
        val proposal = SyncMerge.proposeAfterRequestDecided(live, status, note, T3)
            .copy(expectedLocalRevision = expected)
        val decision = SyncCas.apply(live, proposal)
        val newer = editTiming != EditTiming.NONE
        // Hard-delete always tombstones (PII scrub); dirty drafts become a Review note (#71).
        if (action == Action.HARD_DELETE) {
            assertEquals(caseName, RequestDecisionKind.HARD_DELETED, decision.kind)
            assertNotNull(caseName, decision.store.single().deletedAt)
            assertEquals(caseName, "", decision.store.single().firstName)
            assertFalse(caseName, decision.store.single().dirty)
            if (newer || SyncMerge.hasUnsyncedDraft(live)) {
                assertEquals(
                    caseName,
                    SyncMerge.HARD_DELETE_DISCARDED_EDIT_NOTE,
                    decision.conflict!!.message,
                )
            }
            return
        }
        if (newer) {
            assertEquals(caseName, RequestDecisionKind.DRAFT_KEPT, decision.kind)
            assertTrue(caseName, decision.store.single().dirty)
            assertEquals(caseName, live.firstName, decision.store.single().firstName)
            assertNull(caseName, decision.store.single().pendingChangeRequestId)
            return
        }
        when (action) {
            Action.APPROVE -> {
                // Keep submitted local fields; never write pendingServerJson as committed (#70).
                assertEquals(caseName, RequestDecisionKind.APPROVED, decision.kind)
                assertFalse(caseName, decision.store.single().dirty)
                assertEquals(caseName, "Submitted", decision.store.single().firstName)
            }
            else -> {
                // Reject/cancel: no local restore snapshot (#72); pull refreshes. Updates clear dirty.
                assertEquals(caseName, "Submitted", decision.store.single().firstName)
                assertNull(caseName, decision.store.single().pendingChangeRequestId)
                assertNull(caseName, decision.conflict!!.serverJson)
                assertEquals(caseName, RequestDecisionKind.RESTORED, decision.kind)
                assertFalse(caseName, decision.store.single().dirty)
            }
        }
    }

    private fun runPullCase() {
        val softDto = Fixtures.dto(firstName = "PulledServer", revision = 20, updatedAt = T2)
        val pullLive = when (editTiming) {
            EditTiming.NONE ->
                Fixtures.entity(firstName = "Clean", dirty = false, updatedAt = T2, revision = 2)
                    .copy(localRevision = 1L)
            EditTiming.BEFORE_NETWORK, EditTiming.DURING_NETWORK ->
                Fixtures.entity(firstName = "LocalNewer", dirty = true, updatedAt = T3, revision = 2)
                    .copy(localRevision = 5L)
        }
        val captured = when (editTiming) {
            EditTiming.NONE -> 1L
            EditTiming.BEFORE_NETWORK -> 5L
            EditTiming.DURING_NETWORK -> 4L
        }
        val pull = SyncMerge.applyPulled(pullLive, softDto)
        if (pull.keptLocal) {
            assertTrue(caseName, editTiming != EditTiming.NONE)
            assertEquals(caseName, "LocalNewer", pull.entity.firstName)
        } else {
            val decision = SyncCas.apply(
                pullLive,
                SyncCas.Proposal(
                    expectedLocalRevision = captured,
                    matched = pull.entity,
                    clearPendingOnMismatch = false,
                ),
            )
            when (editTiming) {
                EditTiming.NONE, EditTiming.BEFORE_NETWORK ->
                    assertEquals(caseName, "PulledServer", decision.store.single().firstName)
                EditTiming.DURING_NETWORK -> {
                    assertEquals(caseName, RequestDecisionKind.DRAFT_KEPT, decision.kind)
                    assertEquals(caseName, "LocalNewer", decision.store.single().firstName)
                    assertTrue(caseName, decision.store.single().dirty)
                }
            }
        }
        val hard = Fixtures.dto(firstName = "X", mobile = "9000000099", revision = 21)
            .copy(deletedAt = T3, hardDeletedAt = T3)
        val hardPull = SyncMerge.applyPulled(pullLive, hard)
        assertFalse(caseName, hardPull.keptLocal)
        assertEquals(caseName, "", hardPull.entity.firstName)
        assertNull(caseName, hardPull.entity.mobile)
    }

    private fun pendingRow(submittedRev: Long, serverPresent: Boolean): VoterEntity {
        val serverJson = if (serverPresent) {
            SyncJson.json.encodeToString(
                VoterDto.serializer(),
                Fixtures.dto(firstName = "ServerCopy", party = "TDP", revision = 9),
            )
        } else {
            null
        }
        return Fixtures.entity(firstName = "Submitted", party = "BJP", revision = 2, dirty = false)
            .copy(
                localRevision = submittedRev,
                pendingSubmittedRevision = submittedRev,
                pendingChangeRequestId = 42L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = serverJson,
            )
    }

    @Test
    fun `reject create revision 0 clears dirty`() {
        val create = Fixtures.entity(firstName = "CreateMe", revision = 0, dirty = false)
            .copy(
                localRevision = 1L,
                pendingSubmittedRevision = 1L,
                pendingChangeRequestId = 9L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
            )
        val decision = SyncMerge.afterRequestDecided(create, "rejected", "Nope", T3)
        assertEquals(RequestDecisionKind.DRAFT_KEPT, decision.kind)
        assertFalse(decision.store.single().dirty)
        assertNull(decision.store.single().pendingChangeRequestId)
    }

    @Test
    fun `cancel create revision 0 clears dirty`() {
        val create = Fixtures.entity(firstName = "CreateMe", revision = 0, dirty = false)
            .copy(
                localRevision = 2L,
                pendingSubmittedRevision = 2L,
                pendingChangeRequestId = 10L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
            )
        val decision = SyncMerge.afterRequestDecided(create, "cancelled", "Withdrawn", T3)
        assertEquals(RequestDecisionKind.DRAFT_KEPT, decision.kind)
        assertFalse(decision.store.single().dirty)
        assertNull(decision.store.single().pendingChangeRequestId)
    }

    companion object {
        @JvmStatic
        @Parameterized.Parameters(name = "{0}")
        fun data(): List<Array<Any>> {
            val rows = mutableListOf<Array<Any>>()
            val actions = listOf(
                Action.APPROVE, Action.REJECT, Action.CANCEL,
                Action.HARD_DELETE, Action.REFRESH, Action.PULL,
            )
            for (action in actions) {
                for (timing in EditTiming.entries) {
                    for (serverPresent in listOf(true, false)) {
                        if (action == Action.PULL && !serverPresent) continue
                        val name = "$action|$timing|server=${if (serverPresent) "yes" else "no"}"
                        rows += arrayOf(name, action, timing, serverPresent)
                    }
                }
            }
            return rows
        }
    }
}
