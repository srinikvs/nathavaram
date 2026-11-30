package app.nathavaram.voters.sync

import app.nathavaram.voters.Fixtures
import app.nathavaram.voters.Fixtures.VOTER_1
import app.nathavaram.voters.Fixtures.VOTER_2
import app.nathavaram.voters.Fixtures.T1
import app.nathavaram.voters.Fixtures.T2
import app.nathavaram.voters.Fixtures.T3
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SyncMergeTest {

    private fun result(
        status: String,
        record: VoterDto? = null,
        revision: Long? = null,
        message: String? = null,
        changeRequestId: Long? = null,
    ) = PushResult(
        voterId = VOTER_1,
        status = status,
        message = message,
        serverRevision = revision,
        serverRecord = record,
        changeRequestId = changeRequestId,
    )

    // --- push snapshot ---

    @Test
    fun `push change is a full snapshot keyed on voter_id with no base revision for a new row`() {
        val change = SyncMerge.toPushChange(Fixtures.entity(revision = 0, dirty = true))

        assertEquals(VOTER_1, change.voterId)
        assertEquals("12-A", change.houseNo)
        assertEquals("Main Street", change.street)
        assertNull(change.baseRevision)
        assertFalse(change.deleted)
    }

    @Test
    fun `push change carries the last seen server revision as base_revision`() {
        val change = SyncMerge.toPushChange(Fixtures.entity(revision = 9, dirty = true))

        assertEquals(9L, change.baseRevision)
    }

    // --- applied ---

    @Test
    fun `applied replaces the local row with server_record and clears dirty`() {
        val pushed = Fixtures.entity(updatedAt = T2, revision = 3, dirty = true)
        val record = Fixtures.dto(updatedAt = T2, revision = 8, party = "BJP")

        val decision = SyncMerge.applyPushResult(pushed, pushed, result("applied", record), T3)

        val stored = decision.store.single()
        assertEquals(PushKind.APPLIED, decision.kind)
        assertFalse(stored.dirty)
        assertEquals(8L, stored.revision)
        assertEquals("BJP", stored.party)
        assertNull(decision.conflict)
    }

    @Test
    fun `applied keeps a newer local edit dirty and moves its base revision forward`() {
        val pushed = Fixtures.entity(updatedAt = T1, revision = 3, dirty = true).copy(localRevision = 1L)
        val editedMeanwhile = pushed.copy(updatedAt = T3, firstName = "Edited", localRevision = 2L)
        val record = Fixtures.dto(updatedAt = T1, revision = 8)

        val decision = SyncMerge.applyPushResult(editedMeanwhile, pushed, result("applied", record), T3)

        val stored = decision.store.single()
        assertTrue(stored.dirty)
        assertEquals("Edited", stored.firstName)
        assertEquals(8L, stored.revision)
    }

    // --- conflict ---

    @Test
    fun `stale base revision conflict replaces local row with the server record and reports it`() {
        val pushed = Fixtures.entity(updatedAt = T3, revision = 2, dirty = true, firstName = "LocalEdit")
        val record = Fixtures.dto(updatedAt = T2, revision = 6, firstName = "ServerEdit")

        val decision = SyncMerge.applyPushResult(pushed, pushed, result("conflict", record, message = "stale"), T3)

        val stored = decision.store.single()
        assertEquals(PushKind.CONFLICT, decision.kind)
        assertEquals("ServerEdit", stored.firstName)
        assertEquals(6L, stored.revision)
        assertFalse(stored.dirty)
        val conflict = decision.conflict
        assertNotNull(conflict)
        assertEquals("conflict", conflict!!.kind)
        assertNull(conflict.serverJson)
        val meta = ConflictDiff.decodeMeta(conflict.localJson)
        assertNotNull(meta)
        assertEquals("LocalEdit", meta!!.localValues["first_name"])
        assertTrue(meta.changedFields.contains("first_name"))
    }

    @Test
    fun `conflict without a server record leaves the local row dirty`() {
        val pushed = Fixtures.entity(dirty = true)

        val decision = SyncMerge.applyPushResult(pushed, pushed, result("conflict"), T3)

        assertTrue(decision.store.isEmpty())
        assertNotNull(decision.conflict)
    }

    @Test
    fun `conflict diff lists only the fields that differ`() {
        val local = SyncMerge.toDto(Fixtures.entity(firstName = "LocalEdit", party = "TDP"))
        val server = Fixtures.dto(firstName = "ServerEdit", party = "TDP")

        val labels = ConflictDiff.diff(local, server).map { it.label }

        assertEquals(listOf("FirstName"), labels)
    }

    // --- pending_approval ---

    @Test
    fun `pending_approval keeps the local edit and records the request id`() {
        val pushed = Fixtures.entity(updatedAt = T3, revision = 2, dirty = true, firstName = "LocalEdit", party = "BJP")
            .copy(localRevision = 3L)
        val server = Fixtures.dto(updatedAt = T2, revision = 2, firstName = "ServerOld", party = "TDP")

        val decision = SyncMerge.applyPushResult(
            pushed,
            pushed,
            result("pending_approval", record = server, revision = 2, changeRequestId = 42L, message = "Submitted for approval"),
            T3,
        )

        assertEquals(PushKind.PENDING_APPROVAL, decision.kind)
        assertNull(decision.conflict)
        val stored = decision.store.single()
        assertEquals("LocalEdit", stored.firstName)
        assertEquals("BJP", stored.party)
        assertFalse(stored.dirty)
        assertEquals(42L, stored.pendingChangeRequestId)
        assertEquals(ResultStatus.PENDING_APPROVAL, stored.pendingApprovalStatus)
        assertEquals(3L, stored.pendingSubmittedRevision)
        val meta = SyncMerge.decodePendingMeta(stored.pendingServerJson)
        assertNotNull(meta)
        assertEquals(VOTER_1, meta!!.voterId)
        assertEquals(listOf("first_name", "party").sorted(), meta.changedFields.sorted())
        assertEquals("LocalEdit", meta.localValues["first_name"])
        assertEquals("BJP", meta.localValues["party"])
        assertFalse(stored.pendingServerJson!!.contains("ServerOld"))
    }

    @Test
    fun `edit-during-push pending_approval keeps markers and draft survives approve`() {
        // Push draft rev=1 while operator already saved rev=2 (edit-during-push).
        val pushed = Fixtures.entity(updatedAt = T1, revision = 2, dirty = true, firstName = "FirstEdit")
            .copy(localRevision = 1L)
        val newer = pushed.copy(updatedAt = T3, firstName = "SecondEdit", dirty = true, localRevision = 2L)
        val server = Fixtures.dto(updatedAt = T2, revision = 2, firstName = "ServerOld")

        val ack = SyncMerge.applyPushResult(
            newer,
            pushed,
            result("pending_approval", record = server, revision = 2, changeRequestId = 42L),
            T3,
        )
        assertEquals(PushKind.PENDING_APPROVAL, ack.kind)
        val afterAck = ack.store.single()
        assertTrue(afterAck.dirty)
        assertEquals("SecondEdit", afterAck.firstName)
        assertEquals(42L, afterAck.pendingChangeRequestId)
        assertEquals(1L, afterAck.pendingSubmittedRevision)
        assertEquals(2L, afterAck.localRevision)

        // Later pending_exists for the same id must NOT clean the newer draft (lostAck tightened).
        val exists = SyncMerge.applyPushResult(
            afterAck,
            afterAck,
            result("pending_exists", message = "already pending", changeRequestId = 42L),
            T3,
        )
        assertTrue(exists.store.single().dirty)
        assertEquals(1L, exists.store.single().pendingSubmittedRevision)

        // Approve CAS against submitted rev=1 keeps the newer dirty draft.
        val approved = SyncMerge.afterRequestDecided(afterAck, "approved", null, T3)
        assertEquals(RequestDecisionKind.DRAFT_KEPT, approved.kind)
        assertTrue(approved.store.single().dirty)
        assertEquals("SecondEdit", approved.store.single().firstName)
        assertNull(approved.store.single().pendingChangeRequestId)
    }

    @Test
    fun `pull keeps pending markers even when server revision advances`() {
        val local = Fixtures.entity(
            updatedAt = T3,
            revision = 2,
            dirty = false,
            firstName = "LocalEdit",
            party = "BJP",
        ).copy(pendingChangeRequestId = 7L, pendingApprovalStatus = ResultStatus.PENDING_APPROVAL)
        val pulled = Fixtures.dto(updatedAt = T2, revision = 9, firstName = "ServerNew", party = "INC")

        val decision = SyncMerge.applyPulled(local, pulled)

        assertTrue(decision.keptLocal)
        assertEquals("LocalEdit", decision.entity.firstName)
        assertEquals(7L, decision.entity.pendingChangeRequestId)
        assertEquals(9L, decision.entity.revision)
        // Pending meta refreshed against pulled server; no full server row stored (#72).
        val meta = SyncMerge.decodePendingMeta(decision.entity.pendingServerJson)
        assertNotNull(meta)
        assertEquals("LocalEdit", meta!!.localValues["first_name"])
        assertEquals("BJP", meta.localValues["party"])
        assertFalse(decision.entity.pendingServerJson!!.contains("ServerNew"))
    }

    @Test
    fun `pending_exists keeps the local draft dirty`() {
        val pushed = Fixtures.entity(updatedAt = T3, revision = 2, dirty = true, firstName = "SecondEdit", party = "INC")
        val decision = SyncMerge.applyPushResult(
            pushed,
            pushed,
            result("pending_exists", record = Fixtures.dto(firstName = "Server", revision = 2), message = "pending"),
            T3,
        )
        assertEquals(PushKind.PENDING_EXISTS, decision.kind)
        assertTrue(decision.store.single().dirty)
        assertEquals("SecondEdit", decision.store.single().firstName)
    }

    @Test
    fun `server_error keeps the row dirty for retry`() {
        val pushed = Fixtures.entity(dirty = true, firstName = "KeepMe")
        val decision = SyncMerge.applyPushResult(pushed, pushed, result("server_error", message = "db"), T3)
        assertEquals(PushKind.SERVER_ERROR, decision.kind)
        assertTrue(decision.store.single().dirty)
        assertEquals("KeepMe", decision.store.single().firstName)
        assertEquals(1, decision.store.single().serverErrorCount)
        assertNull(decision.conflict)
    }

    @Test
    fun `server_error parks under Review after limit`() {
        var local = Fixtures.entity(dirty = true, firstName = "KeepMe").copy(serverErrorCount = 0)
        repeat(SyncMerge.SERVER_ERROR_LIMIT - 1) {
            val d = SyncMerge.applyPushResult(local, local, result("server_error", message = "db"), T3)
            assertNull(d.conflict)
            local = d.store.single()
            assertTrue(local.dirty)
            assertFalse(local.parked)
        }
        val parked = SyncMerge.applyPushResult(local, local, result("server_error", message = "db"), T3)
        assertEquals(PushKind.SERVER_ERROR, parked.kind)
        assertFalse(parked.store.single().dirty)
        assertTrue(parked.store.single().parked)
        assertEquals(0, parked.store.single().serverErrorCount)
        assertEquals(SyncMerge.SERVER_ERROR_PARKED_NOTE, parked.conflict!!.message)
        assertNull(parked.conflict!!.serverJson)
    }

    @Test
    fun `parked draft survives pull of a newer server revision`() {
        val local = Fixtures.entity(dirty = false, firstName = "ParkedEdit", party = "BJP", revision = 2)
            .copy(parked = true, localRevision = 3L)
        val pulled = Fixtures.dto(updatedAt = T3, revision = 9, firstName = "ServerNew", party = "INC")
        val decision = SyncMerge.applyPulled(local, pulled, T3)
        assertTrue(decision.keptLocal)
        assertEquals("ParkedEdit", decision.entity.firstName)
        assertEquals("BJP", decision.entity.party)
        assertTrue(decision.entity.parked)
        assertEquals(9L, decision.entity.revision)
    }

    @Test
    fun `pull of newer revision over older dirty draft adds names-only Review note`() {
        val local = Fixtures.entity(updatedAt = T1, dirty = true, firstName = "OldDraft", party = "BJP", revision = 2)
            .copy(localRevision = 2L)
        val pulled = Fixtures.dto(updatedAt = T3, revision = 9, firstName = "ServerNew", party = "INC")
        val decision = SyncMerge.applyPulled(local, pulled, T3)
        assertFalse(decision.keptLocal)
        assertEquals("ServerNew", decision.entity.firstName)
        assertNotNull(decision.conflict)
        assertEquals(SyncMerge.PULL_DISCARDED_DIRTY_NOTE, decision.conflict!!.message)
        val meta = SyncMerge.decodePendingMeta(decision.conflict!!.localJson)
        assertNotNull(meta)
        assertTrue(meta!!.localValues.isEmpty())
        assertTrue(meta.changedFields.isNotEmpty())
    }

    @Test
    fun `after reject clears markers without restoring from local snapshot`() {
        val meta = SyncMerge.encodePendingMeta(
            Fixtures.entity(firstName = "LocalEdit", party = "BJP", revision = 2),
            Fixtures.dto(firstName = "ServerCurrent", party = "TDP", revision = 9),
        )
        val local = Fixtures.entity(firstName = "LocalEdit", party = "BJP", revision = 2, dirty = false)
            .copy(
                localRevision = 4L,
                pendingSubmittedRevision = 4L,
                pendingChangeRequestId = 9L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = meta,
            )
        val decision = SyncMerge.afterRequestDecided(local, "rejected", "Wrong party", T3)
        assertEquals(RequestDecisionKind.RESTORED, decision.kind)
        assertFalse(decision.store.single().dirty)
        // Submitted values stay until pull refreshes; never apply a local server snapshot (#72).
        assertEquals("LocalEdit", decision.store.single().firstName)
        assertEquals("BJP", decision.store.single().party)
        assertNull(decision.store.single().pendingChangeRequestId)
        assertNull(decision.store.single().pendingServerJson)
        assertEquals(
            "${SyncMerge.REJECTED_BY_REVIEWER_NOTE} (note:${"Wrong party".length})",
            decision.conflict?.message,
        )
        assertNull(decision.conflict!!.serverJson)
    }

    @Test
    fun `after reject of create clears dirty so it is not re-pushed`() {
        val local = Fixtures.entity(firstName = "LocalEdit", party = "BJP", revision = 0, dirty = false)
            .copy(
                localRevision = 2L,
                pendingSubmittedRevision = 2L,
                pendingChangeRequestId = 9L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = null,
            )
        val decision = SyncMerge.afterRequestDecided(local, "rejected", "Wrong party", T3)
        assertEquals(RequestDecisionKind.DRAFT_KEPT, decision.kind)
        assertFalse(decision.store.single().dirty)
        assertEquals("LocalEdit", decision.store.single().firstName)
        assertNull(decision.store.single().pendingChangeRequestId)
        assertEquals(
            "${SyncMerge.REJECTED_BY_REVIEWER_NOTE} (note:${"Wrong party".length})",
            decision.conflict?.message,
        )
    }

    @Test
    fun `after approve clears markers without applying stale pendingServerJson`() {
        // Snapshot predates approval (old server values). Must not become the committed row.
        val stale = Fixtures.dto(firstName = "StaleOld", party = "TDP", revision = 2)
        val local = Fixtures.entity(firstName = "SubmittedEdit", party = "BJP", revision = 2, dirty = false)
            .copy(
                localRevision = 5L,
                pendingSubmittedRevision = 5L,
                pendingChangeRequestId = 9L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = SyncJson.json.encodeToString(VoterDto.serializer(), stale),
            )
        val decision = SyncMerge.afterRequestDecided(local, "approved", null, T3)
        assertEquals(RequestDecisionKind.APPROVED, decision.kind)
        assertFalse(decision.store.single().dirty)
        assertEquals("SubmittedEdit", decision.store.single().firstName)
        assertEquals("BJP", decision.store.single().party)
        assertEquals(2L, decision.store.single().revision)
        assertNull(decision.store.single().pendingChangeRequestId)
        assertNull(decision.store.single().pendingServerJson)
        assertEquals(0, decision.store.single().pendingAbsentCount)
    }

    @Test
    fun `after approve keeps a newer local draft via CAS`() {
        val server = Fixtures.dto(firstName = "ServerNormalized", party = "TDP", revision = 11)
        val local = Fixtures.entity(firstName = "SecondEdit", party = "INC", revision = 2, dirty = true)
            .copy(
                localRevision = 6L,
                pendingSubmittedRevision = 5L,
                pendingChangeRequestId = 9L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = SyncJson.json.encodeToString(VoterDto.serializer(), server),
            )
        val decision = SyncMerge.afterRequestDecided(local, "approved", null, T3)
        assertEquals(RequestDecisionKind.DRAFT_KEPT, decision.kind)
        assertTrue(decision.store.single().dirty)
        assertEquals("SecondEdit", decision.store.single().firstName)
        assertNull(decision.store.single().pendingChangeRequestId)
        assertEquals(SyncMerge.APPROVED_NEWER_EDIT_NOTE, decision.conflict!!.message)
    }

    @Test
    fun `after approve with dirty flag keeps draft even when revisions match`() {
        // Belt for #68: dirty alone is enough — do not rely only on localRevision CAS.
        val server = Fixtures.dto(firstName = "ServerNormalized", revision = 11)
        val local = Fixtures.entity(firstName = "StillEditing", party = "INC", revision = 2, dirty = true)
            .copy(
                localRevision = 5L,
                pendingSubmittedRevision = 5L,
                pendingChangeRequestId = 9L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = SyncJson.json.encodeToString(VoterDto.serializer(), server),
            )
        val decision = SyncMerge.afterRequestDecided(local, "approved", null, T3)
        assertEquals(RequestDecisionKind.DRAFT_KEPT, decision.kind)
        assertTrue(decision.store.single().dirty)
        assertEquals("StillEditing", decision.store.single().firstName)
        assertNull(decision.store.single().pendingChangeRequestId)
        assertEquals(SyncMerge.APPROVED_NEWER_EDIT_NOTE, decision.conflict!!.message)
    }

    @Test
    fun `after reject keeps a newer dirty draft`() {
        val server = Fixtures.dto(firstName = "ServerOld", party = "TDP", revision = 2)
        val local = Fixtures.entity(firstName = "SecondEdit", party = "INC", revision = 2, dirty = true)
            .copy(
                localRevision = 3L,
                pendingSubmittedRevision = 2L,
                pendingChangeRequestId = 9L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = SyncJson.json.encodeToString(VoterDto.serializer(), server),
            )
        val decision = SyncMerge.afterRequestDecided(local, "rejected", "Nope", T3)
        assertEquals(RequestDecisionKind.DRAFT_KEPT, decision.kind)
        assertTrue(decision.store.single().dirty)
        assertEquals("SecondEdit", decision.store.single().firstName)
        assertNull(decision.store.single().pendingChangeRequestId)
    }

    @Test
    fun `hard-delete cancel tombstones instead of restoring PII`() {
        val meta = SyncMerge.encodePendingMeta(
            Fixtures.entity(firstName = "LocalEdit", mobile = "9000000099", revision = 2),
            Fixtures.dto(firstName = "Scrubme", mobile = "9000000066", revision = 4),
        )
        val local = Fixtures.entity(firstName = "LocalEdit", mobile = "9000000099", revision = 2, dirty = false)
            .copy(
                localRevision = 1L,
                pendingSubmittedRevision = 1L,
                pendingChangeRequestId = 11L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = meta,
            )
        val decision = SyncMerge.afterRequestDecided(
            local,
            "cancelled",
            SyncMerge.HARD_DELETE_CANCEL_NOTE,
            T3,
        )
        assertEquals(RequestDecisionKind.HARD_DELETED, decision.kind)
        val stored = decision.store.single()
        assertNotNull(stored.deletedAt)
        assertEquals("", stored.firstName)
        assertNull(stored.mobile)
        assertNull(stored.pendingChangeRequestId)
        assertNull(stored.pendingServerJson)
        // Pending draft discarded into Review (minimized PendingMeta; never serverJson).
        assertEquals(SyncMerge.HARD_DELETE_DISCARDED_EDIT_NOTE, decision.conflict!!.message)
        assertNull(decision.conflict!!.serverJson)
        assertFalse(decision.conflict!!.localJson!!.contains("9000000066"))
        assertFalse(decision.conflict!!.localJson!!.contains("9000000099"))
        assertFalse(decision.conflict!!.localJson!!.contains("LocalEdit"))
        val conflictMeta = ConflictDiff.decodeMeta(decision.conflict!!.localJson)!!
        assertTrue(conflictMeta.changedFields.isNotEmpty())
        assertTrue(conflictMeta.localValues.isEmpty())
    }

    @Test
    fun `hard-delete discard conflict stores field names only never values`() {
        val local = Fixtures.entity(
            firstName = "Draft",
            mobile = "9000000099",
            dirty = true,
            caste = "Reddy",
        )
        val note = SyncMerge.hardDeleteDiscardConflict(local, T3)!!
        assertEquals(SyncMerge.KIND_HARD_DELETED, note.kind)
        assertEquals(SyncMerge.HARD_DELETE_DISCARDED_EDIT_NOTE, note.message)
        assertNull(note.serverJson)
        val meta = ConflictDiff.decodeMeta(note.localJson)
        assertNotNull(meta)
        assertTrue(meta!!.changedFields.contains("first_name"))
        assertTrue(meta.changedFields.contains("mobile"))
        assertTrue(meta.localValues.isEmpty())
        assertFalse(note.localJson!!.contains("9000000099"))
        assertFalse(note.localJson!!.contains("Draft"))
        assertFalse(note.localJson!!.contains("Reddy"))
        assertNull(SyncMerge.hardDeleteDiscardConflict(local.copy(dirty = false), T3))
        assertNotNull(
            SyncMerge.hardDeleteDiscardConflict(
                local.copy(dirty = false, pendingChangeRequestId = 1L),
                T3,
            ),
        )
    }

    @Test
    fun `encodePendingMeta without server baseline stores names only`() {
        val local = Fixtures.entity(firstName = "LocalOnly", mobile = "9000000088", party = "BJP")
        val raw = SyncMerge.encodePendingMeta(local, server = null)
        val meta = SyncMerge.decodePendingMeta(raw)!!
        assertTrue(meta.changedFields.contains("first_name"))
        assertTrue(meta.changedFields.contains("mobile"))
        assertTrue(meta.localValues.isEmpty())
        assertFalse(raw.contains("LocalOnly"))
        assertFalse(raw.contains("9000000088"))
    }

    @Test
    fun `cancelled with similar free-text note does not hard-delete`() {
        val meta = SyncMerge.encodePendingMeta(
            Fixtures.entity(firstName = "LocalEdit", revision = 2),
            Fixtures.dto(firstName = "ServerOld", party = "TDP", revision = 2),
        )
        val local = Fixtures.entity(firstName = "LocalEdit", revision = 2, dirty = false)
            .copy(
                localRevision = 1L,
                pendingSubmittedRevision = 1L,
                pendingChangeRequestId = 11L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = meta,
            )
        val decision = SyncMerge.afterRequestDecided(
            local,
            "cancelled",
            "Request permanently deleted by operator",
            T3,
        )
        assertEquals(RequestDecisionKind.RESTORED, decision.kind)
        // No local restore snapshot — submitted values stay until pull (#72).
        assertEquals("LocalEdit", decision.store.single().firstName)
        assertNull(decision.store.single().deletedAt)
        assertEquals(
            "${SyncMerge.CANCELLED_BY_REVIEWER_NOTE} (note:${"Request permanently deleted by operator".length})",
            decision.conflict!!.message,
        )
    }

    @Test
    fun `pull hard-delete tombstones even while pending`() {
        val local = Fixtures.entity(firstName = "LocalEdit", mobile = "9000000099", revision = 2, dirty = false)
            .copy(
                pendingChangeRequestId = 7L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = "{}",
                localRevision = 3L,
            )
        val pulled = Fixtures.dto(firstName = "Leaked", mobile = "9000000009", revision = 9)
            .copy(deletedAt = T3, hardDeletedAt = T3)

        val decision = SyncMerge.applyPulled(local, pulled)

        assertFalse(decision.keptLocal)
        assertNotNull(decision.entity.deletedAt)
        assertEquals("", decision.entity.firstName)
        assertNull(decision.entity.mobile)
        assertNull(decision.entity.pendingChangeRequestId)
        assertEquals(3L, decision.entity.localRevision)
    }

    @Test
    fun `pending_exists without server record keeps the draft dirty`() {
        val pushed = Fixtures.entity(dirty = true, firstName = "CreateMe").copy(localRevision = 1L)
        val decision = SyncMerge.applyPushResult(
            pushed,
            pushed,
            result("pending_exists", message = "already pending"),
            T3,
        )
        assertEquals(PushKind.PENDING_EXISTS, decision.kind)
        assertTrue(decision.store.single().dirty)
        assertEquals("CreateMe", decision.store.single().firstName)
        assertNotNull(decision.conflict)
    }

    @Test
    fun `pending_exists with change_request_id links a lost-ack same draft`() {
        // Recorded submitted revision must equal pushed.localRevision (#75 C1).
        val pushed = Fixtures.entity(dirty = true, firstName = "Mine").copy(
            localRevision = 2L,
            pendingSubmittedRevision = 2L,
            pendingChangeRequestId = null,
        )
        val decision = SyncMerge.applyPushResult(
            pushed,
            pushed,
            result("pending_exists", message = "already pending", changeRequestId = 55L),
            T3,
        )
        val stored = decision.store.single()
        assertFalse(stored.dirty)
        assertEquals(55L, stored.pendingChangeRequestId)
        assertEquals(2L, stored.pendingSubmittedRevision)
        assertNull(decision.conflict)
    }

    @Test
    fun `pending_exists without recorded submitted revision is not lost-ack`() {
        val pushed = Fixtures.entity(dirty = true, firstName = "Mine").copy(localRevision = 2L)
        val decision = SyncMerge.applyPushResult(
            pushed,
            pushed,
            result("pending_exists", message = "already pending", changeRequestId = 55L),
            T3,
        )
        val stored = decision.store.single()
        assertTrue(stored.dirty)
        assertNull(stored.pendingChangeRequestId)
        assertNotNull(decision.conflict)
    }

    @Test
    fun `pending_exists without owned change_request_id keeps dirty and does not attach markers`() {
        val pushed = Fixtures.entity(dirty = true, firstName = "OtherUsersBlock")
            .copy(localRevision = 1L)
        val decision = SyncMerge.applyPushResult(
            pushed,
            pushed,
            result("pending_exists", message = "already pending", changeRequestId = null),
            T3,
        )
        val stored = decision.store.single()
        assertTrue(stored.dirty)
        assertNull(stored.pendingChangeRequestId)
        assertNull(stored.pendingSubmittedRevision)
        assertNotNull(decision.conflict)
    }

    @Test
    fun `conflict does not overwrite a newer dirty draft than the pushed version`() {
        val pushed = Fixtures.entity(updatedAt = T1, revision = 2, dirty = true, firstName = "Pushed")
            .copy(localRevision = 1L)
        val newer = pushed.copy(updatedAt = T3, firstName = "SecondEdit", dirty = true, localRevision = 2L)
        val record = Fixtures.dto(updatedAt = T2, revision = 6, firstName = "ServerEdit")

        val decision = SyncMerge.applyPushResult(
            newer,
            pushed,
            result("conflict", record, message = "race"),
            T3,
        )

        assertEquals(PushKind.CONFLICT_DRAFT_KEPT, decision.kind)
        assertTrue(decision.store.single().dirty)
        assertEquals("SecondEdit", decision.store.single().firstName)
        assertEquals(6L, decision.store.single().revision)
        assertEquals("conflict_draft_kept", decision.conflict!!.kind)
    }

    @Test
    fun `pending_exists with newer localRevision than submitted keeps dirty and submittedRevision`() {
        val pushed = Fixtures.entity(firstName = "DraftB", dirty = true, revision = 2)
            .copy(localRevision = 3L)
        val local = pushed.copy(
            pendingChangeRequestId = 201L,
            pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
            pendingSubmittedRevision = 2L,
            pendingServerJson = SyncJson.json.encodeToString(
                VoterDto.serializer(),
                Fixtures.dto(firstName = "Server", revision = 2),
            ),
        )
        val decision = SyncMerge.applyPushResult(
            local,
            pushed,
            result("pending_exists", message = "already pending", changeRequestId = 201L),
            T3,
        )
        assertEquals(PushKind.PENDING_EXISTS, decision.kind)
        val stored = decision.store.single()
        assertTrue(stored.dirty)
        assertEquals("DraftB", stored.firstName)
        assertEquals(2L, stored.pendingSubmittedRevision)
        assertEquals(201L, stored.pendingChangeRequestId)
        assertEquals(3L, stored.localRevision)
    }

    @Test
    fun `after approve keeps draft B that stayed dirty through pending_exists`() {
        val server = Fixtures.dto(firstName = "ApprovedA", party = "TDP", revision = 11)
        val local = Fixtures.entity(firstName = "DraftB", party = "INC", revision = 2, dirty = true)
            .copy(
                localRevision = 3L,
                pendingSubmittedRevision = 2L,
                pendingChangeRequestId = 201L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = SyncJson.json.encodeToString(VoterDto.serializer(), server),
            )
        val decision = SyncMerge.afterRequestDecided(local, "approved", null, T3)
        assertEquals(RequestDecisionKind.DRAFT_KEPT, decision.kind)
        assertTrue(decision.store.single().dirty)
        assertEquals("DraftB", decision.store.single().firstName)
        assertNull(decision.store.single().pendingChangeRequestId)
    }

    @Test
    fun `after reject keeps draft B that stayed dirty through pending_exists`() {
        val server = Fixtures.dto(firstName = "ServerOld", party = "TDP", revision = 2)
        val local = Fixtures.entity(firstName = "DraftB", party = "INC", revision = 2, dirty = true)
            .copy(
                localRevision = 3L,
                pendingSubmittedRevision = 2L,
                pendingChangeRequestId = 201L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = SyncJson.json.encodeToString(VoterDto.serializer(), server),
            )
        val decision = SyncMerge.afterRequestDecided(local, "rejected", "Called 9000000070", T3)
        assertEquals(RequestDecisionKind.DRAFT_KEPT, decision.kind)
        assertTrue(decision.store.single().dirty)
        assertEquals("DraftB", decision.store.single().firstName)
        assertEquals(
            "${SyncMerge.REJECTED_BY_REVIEWER_NOTE} (note:${"Called 9000000070".length})",
            decision.conflict!!.message,
        )
        assertFalse(decision.conflict!!.message!!.contains("9000000070"))
        assertFalse(decision.conflict!!.message!!.contains("Called"))
    }

    @Test
    fun `pull soft-delete while pending hides the row but keeps restore snapshot`() {
        val local = Fixtures.entity(firstName = "LocalEdit", mobile = "9000000099", revision = 2, dirty = false)
            .copy(
                pendingChangeRequestId = 7L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingServerJson = "{}",
                localRevision = 3L,
            )
        val pulled = Fixtures.dto(firstName = "Server", revision = 9, updatedAt = T2)
            .copy(deletedAt = T3)

        val decision = SyncMerge.applyPulled(local, pulled)

        assertTrue(decision.keptLocal)
        assertEquals("LocalEdit", decision.entity.firstName)
        assertEquals(T3, decision.entity.deletedAt)
        assertEquals(7L, decision.entity.pendingChangeRequestId)
        assertNotNull(decision.entity.pendingServerJson)
    }

    // --- validation_error ---

    @Test
    fun `validation_error keeps the row dirty and records the message`() {
        val pushed = Fixtures.entity(dirty = true)

        val decision = SyncMerge.applyPushResult(pushed, pushed, result("validation_error", message = "bad age"), T3)

        assertEquals(PushKind.VALIDATION_ERROR, decision.kind)
        assertTrue(decision.store.isEmpty())
        assertEquals("bad age", decision.conflict?.message)
    }

    // --- tombstones ---

    @Test
    fun `tombstone from pull keeps only the key and drops any personal data the server sent`() {
        val hostile = Fixtures.tombstoneDto().copy(firstName = "Leaked", mobile = "9000000009", lastName = "Leak", street = "Leak St")

        val decision = SyncMerge.applyPulled(Fixtures.entity(), hostile)

        val stored = decision.entity
        assertNotNull(stored.deletedAt)
        assertEquals(VOTER_1, stored.voterId)
        assertEquals("", stored.firstName)
        assertNull(stored.mobile)
        assertNull(stored.lastName)
        assertNull(stored.street)
        assertNull(stored.age)
        assertFalse(stored.dirty)
        assertEquals(7L, stored.revision)
    }

    @Test
    fun `a newer record for a tombstoned voter id revives it`() {
        val tombstone = SyncMerge.fromDto(Fixtures.tombstoneDto(revision = 7))
        val revived = Fixtures.dto(updatedAt = "2026-11-11T13:00:00.000000Z", revision = 8, firstName = "Revived")

        val decision = SyncMerge.applyPulled(tombstone, revived)

        assertEquals("Revived", decision.entity.firstName)
        assertNull(decision.entity.deletedAt)
        assertEquals(8L, decision.entity.revision)
    }

    @Test
    fun `tombstone for an unknown voter id is stored so the row is not resurrected later`() {
        val decision = SyncMerge.applyPulled(null, Fixtures.tombstoneDto())

        assertNotNull(decision.entity.deletedAt)
        assertFalse(decision.keptLocal)
    }

    // --- pull vs dirty ---

    @Test
    fun `pull does not overwrite a dirty local row that is newer`() {
        val local = Fixtures.entity(updatedAt = T3, revision = 2, dirty = true, firstName = "LocalNewer")
        val pulled = Fixtures.dto(updatedAt = T2, revision = 9, firstName = "ServerOlder")

        val decision = SyncMerge.applyPulled(local, pulled)

        assertTrue(decision.keptLocal)
        assertEquals("LocalNewer", decision.entity.firstName)
        assertTrue(decision.entity.dirty)
        assertEquals("revision moves up so the next push is not rejected as stale", 9L, decision.entity.revision)
    }

    @Test
    fun `pull overwrites a dirty local row that is older`() {
        val local = Fixtures.entity(updatedAt = T1, revision = 2, dirty = true, firstName = "LocalOlder")
        val pulled = Fixtures.dto(updatedAt = T2, revision = 9, firstName = "ServerNewer")

        val decision = SyncMerge.applyPulled(local, pulled)

        assertFalse(decision.keptLocal)
        assertEquals("ServerNewer", decision.entity.firstName)
        assertFalse(decision.entity.dirty)
    }

    @Test
    fun `pull overwrites a clean local row`() {
        val local = Fixtures.entity(updatedAt = T3, revision = 2, dirty = false)
        val pulled = Fixtures.dto(updatedAt = T2, revision = 9, firstName = "ServerCopy")

        val decision = SyncMerge.applyPulled(local, pulled)

        assertEquals("ServerCopy", decision.entity.firstName)
    }
}
