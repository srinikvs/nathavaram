package app.nathavaram.voters.sync

import androidx.room.Room
import androidx.test.core.app.ApplicationProvider
import app.nathavaram.voters.Fixtures
import app.nathavaram.voters.Fixtures.VOTER_1
import app.nathavaram.voters.Fixtures.VOTER_2
import app.nathavaram.voters.Fixtures.VOTER_3
import app.nathavaram.voters.Fixtures.T1
import app.nathavaram.voters.Fixtures.T2
import app.nathavaram.voters.Fixtures.T3
import app.nathavaram.voters.store.AppDatabase
import app.nathavaram.voters.store.ConflictEntity
import app.nathavaram.voters.store.SyncStateEntity
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.time.Instant

private class FakeSyncApi : SyncApi {
    val pushRequests = mutableListOf<PushRequest>()
    val pullSince = mutableListOf<Long>()
    val requestedIds = mutableListOf<List<Long>?>()
    val pages = mutableListOf<PullResponse>()
    var onPush: (PushRequest) -> PushResponse = { PushResponse(SERVER_TIME, 1, emptyList()) }
    var myRequests: ChangeRequestPageDto = ChangeRequestPageDto()
    var onMyRequests: ((List<Long>?) -> ChangeRequestPageDto)? = null

    override suspend fun push(request: PushRequest): PushResponse {
        pushRequests += request
        return onPush(request)
    }

    override suspend fun pull(since: Long, limit: Int): PullResponse {
        pullSince += since
        return if (pages.isEmpty()) PullResponse(SERVER_TIME, since, since, false, emptyList()) else pages.removeAt(0)
    }

    override suspend fun myChangeRequests(
        page: Int,
        pageSize: Int,
        ids: List<Long>?,
    ): ChangeRequestPageDto {
        requestedIds += ids
        return onMyRequests?.invoke(ids) ?: myRequests
    }

    companion object {
        const val SERVER_TIME = "2026-11-11T12:00:00.000000Z"
    }
}

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34], application = android.app.Application::class)
class SyncEngineTest {
    private lateinit var db: AppDatabase
    private lateinit var api: FakeSyncApi
    private var deviceNow: Instant = Instant.parse(FakeSyncApi.SERVER_TIME)

    @Before
    fun setUp() {
        db = Room.inMemoryDatabaseBuilder(ApplicationProvider.getApplicationContext(), AppDatabase::class.java)
            .allowMainThreadQueries()
            .build()
        api = FakeSyncApi()
    }

    @After
    fun tearDown() {
        db.close()
    }

    private fun engine() = SyncEngine(db, api, "android-test", now = { T3 }, nowInstant = { deviceNow })

    private fun page(vararg changes: VoterDto, hasMore: Boolean, serverRevision: Long = 99) =
        PullResponse(FakeSyncApi.SERVER_TIME, serverRevision, 0, hasMore, changes.toList())

    @Test
    fun `reject clears pending then pull restores server row and does not re-push`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(Fixtures.entity(VOTER_1, "LocalEdit", dirty = true, updatedAt = T3, party = "BJP", revision = 2))
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME,
                2,
                listOf(
                    PushResult(
                        voterId = VOTER_1,
                        status = ResultStatus.PENDING_APPROVAL,
                        message = "Submitted for approval",
                        serverRevision = 2,
                        serverRecord = Fixtures.dto(firstName = "ServerOld", party = "TDP", revision = 2),
                        changeRequestId = 99L,
                    ),
                ),
            )
        }
        api.myRequests = ChangeRequestPageDto(items = listOf(ChangeRequestDto(99L, "pending")))
        engine().run()
        val pending = dao.get(VOTER_1)!!
        assertEquals("LocalEdit", pending.firstName)
        assertFalse(pending.dirty)
        assertEquals(99L, pending.pendingChangeRequestId)
        assertEquals(1, api.pushRequests.size)
        val meta = SyncMerge.decodePendingMeta(pending.pendingServerJson)
        assertNotNull(meta)
        assertFalse(pending.pendingServerJson!!.contains("ServerOld"))

        // Server bumps revision on reject (#73 H1) so pull delivers the unchanged server row.
        api.myRequests = ChangeRequestPageDto(
            items = listOf(ChangeRequestDto(99L, "rejected", reviewNote = "Wrong party")),
        )
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 3, emptyList()) }
        api.pages.clear()
        api.pages += page(
            Fixtures.dto(firstName = "ServerOld", party = "TDP", revision = 3, updatedAt = T2),
            hasMore = false,
            serverRevision = 3,
        )
        dao.putState(SyncStateEntity(serverRevision = 0))
        engine().run()
        engine().run()
        engine().run()
        assertEquals("no resubmit loop after reject", 1, api.pushRequests.size)
        val afterReject = dao.get(VOTER_1)!!
        assertNull(afterReject.pendingChangeRequestId)
        assertFalse(afterReject.dirty)
        assertEquals("ServerOld", afterReject.firstName)
        assertEquals("TDP", afterReject.party)
        assertEquals(3L, afterReject.revision)
        assertEquals(
            "${SyncMerge.REJECTED_BY_REVIEWER_NOTE} (note:${"Wrong party".length})",
            db.conflictDao().get(VOTER_1)!!.message,
        )
        assertNull(db.conflictDao().get(VOTER_1)!!.serverJson)
    }

    @Test
    fun `reject create does not re-push across multiple syncs`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "CreateMe", dirty = true, updatedAt = T3, revision = 0)
                .copy(localRevision = 1L),
        )
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME,
                0,
                listOf(
                    PushResult(
                        voterId = VOTER_1,
                        status = ResultStatus.PENDING_APPROVAL,
                        message = "Submitted for approval",
                        changeRequestId = 88L,
                    ),
                ),
            )
        }
        api.myRequests = ChangeRequestPageDto(items = listOf(ChangeRequestDto(88L, "pending")))
        engine().run()
        assertEquals(1, api.pushRequests.size)
        assertFalse(dao.get(VOTER_1)!!.dirty)

        api.myRequests = ChangeRequestPageDto(
            items = listOf(ChangeRequestDto(88L, "rejected", reviewNote = "Duplicate")),
        )
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 0, emptyList()) }
        engine().run()
        assertFalse(dao.get(VOTER_1)!!.dirty)
        assertNull(dao.get(VOTER_1)!!.pendingChangeRequestId)
        engine().run()
        engine().run()
        assertEquals("exactly one push for the create", 1, api.pushRequests.size)
    }

    @Test
    fun `reject settle without pull keeps operator values dirty-false until restore`() = runBlocking {
        // Fetch/pull failure path: markers clear, dirty=false, but values not yet restored.
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "LocalEdit", dirty = false, party = "BJP", revision = 2)
                .copy(
                    localRevision = 4L,
                    pendingSubmittedRevision = 4L,
                    pendingChangeRequestId = 77L,
                    pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                    pendingServerJson = SyncMerge.encodePendingMeta(
                        Fixtures.entity(firstName = "LocalEdit", party = "BJP", revision = 2),
                        Fixtures.dto(firstName = "ServerOld", party = "TDP", revision = 2),
                    ),
                ),
        )
        api.myRequests = ChangeRequestPageDto(
            items = listOf(ChangeRequestDto(77L, "rejected", reviewNote = "Nope")),
        )
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 2, emptyList()) }
        api.pages.clear()
        engine().run()
        val mid = dao.get(VOTER_1)!!
        assertNull(mid.pendingChangeRequestId)
        assertFalse(mid.dirty)
        assertEquals("LocalEdit", mid.firstName)
        // Later sync: pull with bumped revision restores server values.
        api.pages += page(
            Fixtures.dto(firstName = "ServerOld", party = "TDP", revision = 5, updatedAt = T3),
            hasMore = false,
            serverRevision = 5,
        )
        dao.putState(SyncStateEntity(serverRevision = 0))
        engine().run()
        val restored = dao.get(VOTER_1)!!
        assertEquals("ServerOld", restored.firstName)
        assertEquals("TDP", restored.party)
        assertFalse(restored.dirty)
        assertEquals(0, api.pushRequests.size)
    }

    @Test
    fun `pending refresh queries by the local request ids`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "LocalEdit", dirty = false, revision = 2)
                .copy(pendingChangeRequestId = 501L, pendingApprovalStatus = ResultStatus.PENDING_APPROVAL),
        )
        api.onMyRequests = { ids ->
            assertEquals(listOf(501L), ids)
            ChangeRequestPageDto(items = listOf(ChangeRequestDto(501L, "pending")))
        }
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 2, emptyList()) }
        engine().run()
        assertEquals(listOf(listOf(501L)), api.requestedIds)
        assertEquals(501L, dao.get(VOTER_1)!!.pendingChangeRequestId)
    }

    @Test
    fun `refresh skips when a save changes updatedAt during the network call`() = runBlocking {
        val dao = db.voterDao()
        val serverJson = SyncJson.json.encodeToString(
            VoterDto.serializer(),
            Fixtures.dto(firstName = "ServerOld", party = "TDP", revision = 2),
        )
        dao.upsert(
            Fixtures.entity(VOTER_1, "Submitted", dirty = false, updatedAt = T1, revision = 2)
                .copy(
                    localRevision = 3L,
                    pendingSubmittedRevision = 3L,
                    pendingChangeRequestId = 88L,
                    pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                    pendingServerJson = serverJson,
                ),
        )
        api.onMyRequests = {
            // Simulate an operator save while the status fetch is in flight.
            runBlocking {
                dao.upsert(
                    dao.get(VOTER_1)!!.copy(
                        firstName = "EditedDuringRefresh",
                        dirty = true,
                        updatedAt = T3,
                        localRevision = 4L,
                    ),
                )
            }
            ChangeRequestPageDto(items = listOf(ChangeRequestDto(88L, "approved")))
        }
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 2, emptyList()) }
        engine().run()
        val kept = dao.get(VOTER_1)!!
        assertEquals("EditedDuringRefresh", kept.firstName)
        assertTrue(kept.dirty)
        // Skip left markers intact so a later sync (with stable updatedAt) can settle.
        assertEquals(88L, kept.pendingChangeRequestId)
    }

    @Test
    fun `approve with dirty draft keeps the draft and clears pending`() = runBlocking {
        val dao = db.voterDao()
        val serverJson = SyncJson.json.encodeToString(
            VoterDto.serializer(),
            Fixtures.dto(firstName = "ApprovedServer", party = "TDP", revision = 9),
        )
        dao.upsert(
            Fixtures.entity(VOTER_1, "SecondEdit", dirty = true, updatedAt = T3, party = "INC", revision = 2)
                .copy(
                    localRevision = 6L,
                    pendingSubmittedRevision = 5L,
                    pendingChangeRequestId = 91L,
                    pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                    pendingServerJson = serverJson,
                ),
        )
        api.myRequests = ChangeRequestPageDto(items = listOf(ChangeRequestDto(91L, "approved")))
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 9, emptyList()) }
        engine().run()
        val kept = dao.get(VOTER_1)!!
        assertEquals("SecondEdit", kept.firstName)
        assertTrue(kept.dirty)
        assertNull(kept.pendingChangeRequestId)
        assertEquals(SyncMerge.APPROVED_NEWER_EDIT_NOTE, db.conflictDao().get(VOTER_1)!!.message)
    }

    @Test
    fun `pending_exists lost-ack with owned id links and stops re-push`() = runBlocking {
        val dao = db.voterDao()
        // Recorded submitted revision required for lost-ack (#75 C1).
        dao.upsert(
            Fixtures.entity(VOTER_1, "CreateMe", dirty = true, updatedAt = T3, revision = 0)
                .copy(localRevision = 1L, pendingSubmittedRevision = 1L),
        )
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME,
                0,
                listOf(
                    PushResult(
                        voterId = VOTER_1,
                        status = ResultStatus.PENDING_EXISTS,
                        message = "already pending",
                        serverRecord = null,
                        changeRequestId = 44L,
                    ),
                ),
            )
        }
        engine().run()
        val linked = dao.get(VOTER_1)!!
        assertEquals(44L, linked.pendingChangeRequestId)
        assertFalse(linked.dirty)
        assertEquals(1, api.pushRequests.size)

        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 0, emptyList()) }
        api.myRequests = ChangeRequestPageDto(items = listOf(ChangeRequestDto(44L, "pending")))
        engine().run()
        engine().run()
        assertEquals("no re-push loop after linking the blocking request", 1, api.pushRequests.size)
        assertTrue(dao.get(VOTER_1)!!.dirty.not())
    }

    @Test
    fun `edit while pending then pending_exists keeps draft dirty through approve`() = runBlocking {
        val dao = db.voterDao()
        val serverJson = SyncJson.json.encodeToString(
            VoterDto.serializer(),
            Fixtures.dto(firstName = "ServerA", party = "TDP", revision = 2),
        )
        // Draft B: localRevision 3 > pendingSubmittedRevision 2, already linked to request 201.
        dao.upsert(
            Fixtures.entity(VOTER_1, "DraftB", dirty = true, updatedAt = T3, party = "INC", revision = 2)
                .copy(
                    localRevision = 3L,
                    pendingSubmittedRevision = 2L,
                    pendingChangeRequestId = 201L,
                    pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                    pendingServerJson = serverJson,
                ),
        )
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME,
                2,
                listOf(
                    PushResult(
                        voterId = VOTER_1,
                        status = ResultStatus.PENDING_EXISTS,
                        message = "already pending",
                        serverRevision = 2,
                        serverRecord = Fixtures.dto(firstName = "ServerA", revision = 2),
                        changeRequestId = 201L,
                    ),
                ),
            )
        }
        engine().run()
        val afterExists = dao.get(VOTER_1)!!
        assertTrue(afterExists.dirty)
        assertEquals("DraftB", afterExists.firstName)
        assertEquals(2L, afterExists.pendingSubmittedRevision)
        assertEquals(201L, afterExists.pendingChangeRequestId)

        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 2, emptyList()) }
        api.myRequests = ChangeRequestPageDto(items = listOf(ChangeRequestDto(201L, "approved")))
        engine().run()
        val afterApprove = dao.get(VOTER_1)!!
        assertEquals("DraftB", afterApprove.firstName)
        assertTrue(afterApprove.dirty)
        assertNull(afterApprove.pendingChangeRequestId)
        assertEquals(SyncMerge.APPROVED_NEWER_EDIT_NOTE, db.conflictDao().get(VOTER_1)!!.message)
    }

    @Test
    fun `edit while pending then pending_exists keeps draft dirty through reject`() = runBlocking {
        val dao = db.voterDao()
        val serverJson = SyncJson.json.encodeToString(
            VoterDto.serializer(),
            Fixtures.dto(firstName = "ServerA", party = "TDP", revision = 2),
        )
        dao.upsert(
            Fixtures.entity(VOTER_1, "DraftB", dirty = true, updatedAt = T3, party = "INC", revision = 2)
                .copy(
                    localRevision = 3L,
                    pendingSubmittedRevision = 2L,
                    pendingChangeRequestId = 202L,
                    pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                    pendingServerJson = serverJson,
                ),
        )
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME,
                2,
                listOf(
                    PushResult(
                        voterId = VOTER_1,
                        status = ResultStatus.PENDING_EXISTS,
                        message = "already pending",
                        changeRequestId = 202L,
                        serverRecord = Fixtures.dto(firstName = "ServerA", revision = 2),
                    ),
                ),
            )
        }
        engine().run()
        assertTrue(dao.get(VOTER_1)!!.dirty)
        assertEquals(2L, dao.get(VOTER_1)!!.pendingSubmittedRevision)

        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 2, emptyList()) }
        api.myRequests = ChangeRequestPageDto(
            items = listOf(ChangeRequestDto(202L, "rejected", reviewNote = "Nope")),
        )
        engine().run()
        val afterReject = dao.get(VOTER_1)!!
        assertEquals("DraftB", afterReject.firstName)
        assertTrue(afterReject.dirty)
        assertNull(afterReject.pendingChangeRequestId)
    }

    @Test
    fun `whole flow approve reject cancel with dirty draft and lost ack`() = runBlocking {
        val dao = db.voterDao()
        // --- lost ack of our own pending_approval (via pending_exists + change_request_id) ---
        dao.upsert(
            Fixtures.entity(VOTER_1, "DraftA", dirty = true, updatedAt = T2, revision = 1)
                .copy(localRevision = 2L, pendingSubmittedRevision = 2L),
        )
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME,
                1,
                listOf(
                    PushResult(
                        voterId = VOTER_1,
                        status = ResultStatus.PENDING_EXISTS,
                        message = "already pending",
                        serverRevision = 1,
                        serverRecord = Fixtures.dto(firstName = "Server", revision = 1),
                        changeRequestId = 201L,
                    ),
                ),
            )
        }
        engine().run()
        assertFalse(dao.get(VOTER_1)!!.dirty)
        assertEquals(201L, dao.get(VOTER_1)!!.pendingChangeRequestId)
        assertEquals(2L, dao.get(VOTER_1)!!.pendingSubmittedRevision)

        // Edit again while pending → dirty draft; reject must keep it.
        dao.upsert(
            dao.get(VOTER_1)!!.copy(
                firstName = "DraftB",
                dirty = true,
                updatedAt = T3,
                localRevision = 3L,
                party = "INC",
            ),
        )
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 1, emptyList()) }
        api.myRequests = ChangeRequestPageDto(
            items = listOf(ChangeRequestDto(201L, "rejected", reviewNote = "No")),
        )
        engine().run()
        assertEquals("DraftB", dao.get(VOTER_1)!!.firstName)
        assertTrue(dao.get(VOTER_1)!!.dirty)
        assertNull(dao.get(VOTER_1)!!.pendingChangeRequestId)

        // Re-submit path: pending_approval, then cancel with dirty draft kept.
        dao.upsert(
            dao.get(VOTER_1)!!.copy(
                dirty = false,
                pendingChangeRequestId = 202L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingSubmittedRevision = 3L,
                pendingServerJson = SyncJson.json.encodeToString(
                    VoterDto.serializer(),
                    Fixtures.dto(firstName = "Server", revision = 1),
                ),
            ),
        )
        dao.upsert(dao.get(VOTER_1)!!.copy(firstName = "DraftC", dirty = true, localRevision = 4L, updatedAt = T3))
        api.myRequests = ChangeRequestPageDto(
            items = listOf(ChangeRequestDto(202L, "cancelled", reviewNote = "Withdrawn")),
        )
        engine().run()
        assertEquals("DraftC", dao.get(VOTER_1)!!.firstName)
        assertTrue(dao.get(VOTER_1)!!.dirty)
        assertNull(dao.get(VOTER_1)!!.pendingChangeRequestId)

        // Approve with dirty draft kept.
        dao.upsert(
            dao.get(VOTER_1)!!.copy(
                pendingChangeRequestId = 203L,
                pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                pendingSubmittedRevision = 4L,
                pendingServerJson = SyncJson.json.encodeToString(
                    VoterDto.serializer(),
                    Fixtures.dto(firstName = "ApprovedNorm", party = "TDP", revision = 5),
                ),
            ),
        )
        api.myRequests = ChangeRequestPageDto(items = listOf(ChangeRequestDto(203L, "approved")))
        engine().run()
        assertEquals("DraftC", dao.get(VOTER_1)!!.firstName)
        assertTrue(dao.get(VOTER_1)!!.dirty)
        assertNull(dao.get(VOTER_1)!!.pendingChangeRequestId)
        assertEquals(SyncMerge.APPROVED_NEWER_EDIT_NOTE, db.conflictDao().get(VOTER_1)!!.message)
    }

    @Test
    fun `hard-delete cancel tombstones the local row`() = runBlocking {
        val dao = db.voterDao()
        val snapshot = SyncJson.json.encodeToString(
            VoterDto.serializer(),
            Fixtures.dto(firstName = "Scrubme", mobile = "9000000066", revision = 3),
        )
        dao.upsert(
            Fixtures.entity(VOTER_1, "LocalEdit", dirty = false, revision = 2, mobile = "9000000099")
                .copy(
                    pendingChangeRequestId = 77L,
                    pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                    pendingServerJson = snapshot,
                ),
        )
        api.myRequests = ChangeRequestPageDto(
            items = listOf(
                ChangeRequestDto(77L, "cancelled", reviewNote = SyncMerge.HARD_DELETE_CANCEL_NOTE),
            ),
        )
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 3, emptyList()) }
        engine().run()
        val stored = dao.get(VOTER_1)!!
        assertNotNull(stored.deletedAt)
        assertEquals("", stored.firstName)
        assertNull(stored.mobile)
        assertNull(stored.pendingChangeRequestId)
        assertNull(stored.pendingServerJson)
    }

    @Test
    fun `pending_exists keeps the second local draft dirty`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "SecondEdit", dirty = true, updatedAt = T3, party = "INC", revision = 2)
                .copy(pendingChangeRequestId = 5L, pendingApprovalStatus = ResultStatus.PENDING_APPROVAL),
        )
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME,
                2,
                listOf(
                    PushResult(
                        voterId = VOTER_1,
                        status = ResultStatus.PENDING_EXISTS,
                        message = "already pending",
                        serverRevision = 2,
                        serverRecord = Fixtures.dto(firstName = "ServerOld", party = "TDP", revision = 2),
                    ),
                ),
            )
        }
        api.myRequests = ChangeRequestPageDto(items = listOf(ChangeRequestDto(5L, "pending")))
        engine().run()
        val kept = dao.get(VOTER_1)!!
        assertEquals("SecondEdit", kept.firstName)
        assertTrue(kept.dirty)
        assertEquals(5L, kept.pendingChangeRequestId)
    }

    @Test
    fun `one conflict does not drop the rest of the batch`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(Fixtures.entity(VOTER_1, "Alpha", dirty = true, updatedAt = T1))
        dao.upsert(Fixtures.entity(VOTER_2, "Bravo", dirty = true, updatedAt = T2, revision = 2))
        dao.upsert(Fixtures.entity(VOTER_3, "Charlie", dirty = true, updatedAt = T3))
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME, 12,
                listOf(
                    PushResult(VOTER_1, "applied", serverRevision = 10, serverRecord = Fixtures.dto(VOTER_1, "Alpha", updatedAt = T1, revision = 10)),
                    PushResult(VOTER_2, "conflict", message = "changed", serverRecord = Fixtures.dto(VOTER_2, "ServerBravo", updatedAt = T3, revision = 11)),
                    PushResult(VOTER_3, "validation_error", message = "rejected"),
                ),
            )
        }

        val summary = engine().run()

        assertEquals(1, summary.applied)
        assertEquals(1, summary.conflicts)
        assertEquals(1, summary.validationErrors)
        assertTrue(summary.needsAttention)
        val first = dao.get(VOTER_1)!!
        assertFalse(first.dirty)
        assertEquals(10L, first.revision)
        val second = dao.get(VOTER_2)!!
        assertEquals("ServerBravo", second.firstName)
        assertFalse(second.dirty)
        assertTrue(dao.get(VOTER_3)!!.dirty)
        assertEquals(setOf(VOTER_2, VOTER_3), db.conflictDao().all().first().map { it.voterId }.toSet())
    }

    @Test
    fun `push sends full snapshots with base_revision and the device id`() = runBlocking {
        db.voterDao().upsert(Fixtures.entity(VOTER_1, dirty = true, revision = 4))
        db.voterDao().upsert(Fixtures.entity(VOTER_2, dirty = true, revision = 0))

        engine().run()

        val request = api.pushRequests.single()
        assertEquals("android-test", request.deviceId)
        val byId = request.changes.associateBy { it.voterId }
        assertEquals(4L, byId.getValue(VOTER_1).baseRevision)
        assertNull(byId.getValue(VOTER_2).baseRevision)
        assertEquals("12-A", byId.getValue(VOTER_1).houseNo)
    }

    @Test
    fun `nothing is pushed when no row is dirty`() = runBlocking {
        db.voterDao().upsert(Fixtures.entity(dirty = false))

        engine().run()

        assertTrue(api.pushRequests.isEmpty())
    }

    @Test
    fun `an applied push clears an earlier conflict note`() = runBlocking {
        db.voterDao().upsert(Fixtures.entity(dirty = true, updatedAt = T2))
        db.conflictDao().upsert(ConflictEntity(VOTER_1, "validation_error", "old", T1, null, null))
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME, 3,
                listOf(PushResult(VOTER_1, "applied", serverRecord = Fixtures.dto(VOTER_1, updatedAt = T2, revision = 3))),
            )
        }

        engine().run()

        assertNull(db.conflictDao().get(VOTER_1))
    }

    @Test
    fun `pull continues until has_more is false and stores the cursor after each page`() = runBlocking {
        api.pages += page(
            Fixtures.dto(VOTER_1, revision = 1), Fixtures.dto(VOTER_2, revision = 2),
            hasMore = true,
        )
        api.pages += page(Fixtures.dto(VOTER_3, revision = 3), hasMore = false)

        val summary = engine().run()

        assertEquals(listOf(0L, 2L), api.pullSince)
        assertEquals(3, summary.pulled)
        assertEquals(3L, db.voterDao().cursor())
        assertNotNull(db.voterDao().get(VOTER_3))
    }

    @Test
    fun `an empty pull moves the cursor to the server revision`() = runBlocking {
        db.voterDao().putState(SyncStateEntity(serverRevision = 5))
        api.pages += PullResponse(FakeSyncApi.SERVER_TIME, 8, 5, false, emptyList())

        engine().run()

        assertEquals(listOf(5L), api.pullSince)
        assertEquals(8L, db.voterDao().cursor())
    }

    @Test
    fun `pull does not overwrite a dirty local row that is newer`() = runBlocking {
        db.voterDao().upsert(Fixtures.entity(dirty = true, updatedAt = T3, firstName = "LocalNewer", revision = 1))
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 1, emptyList()) }
        api.pages += page(Fixtures.dto(VOTER_1, firstName = "ServerOlder", updatedAt = T2, revision = 7), hasMore = false)

        engine().run()

        val local = db.voterDao().get(VOTER_1)!!
        assertEquals("LocalNewer", local.firstName)
        assertTrue(local.dirty)
        assertEquals(7L, local.revision)
    }

    @Test
    fun `a pulled tombstone removes the voter from search without resurrecting it`() = runBlocking {
        db.voterDao().upsert(Fixtures.entity(dirty = false))
        api.pages += page(Fixtures.tombstoneDto(VOTER_1, revision = 9), hasMore = false)

        engine().run()

        val stored = db.voterDao().get(VOTER_1)!!
        assertNotNull(stored.deletedAt)
        assertEquals("", stored.firstName)
        assertTrue(db.voterDao().search("%", 10).first().isEmpty())
    }

    @Test
    fun `a push result is matched to its row whatever the case of the voter id`() = runBlocking {
        db.voterDao().upsert(Fixtures.entity(VOTER_1, dirty = true, updatedAt = T2, revision = 0))
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME, 3,
                listOf(PushResult(VOTER_1.lowercase(), "applied", serverRecord = Fixtures.dto(VOTER_1, updatedAt = T2, revision = 3))),
            )
        }

        val summary = engine().run()

        assertEquals(1, summary.applied)
        val stored = db.voterDao().get(VOTER_1)!!
        assertFalse(stored.dirty)
        assertEquals(3L, stored.revision)
    }

    @Test
    fun `a revived voter id is pushed with the tombstone revision and clears the tombstone`() = runBlocking {
        val tombstone = Fixtures.entity(VOTER_1, revision = 7).copy(
            firstName = "", lastName = null, houseNo = null, street = null, mobile = null, age = null, deletedAt = T2,
        )
        db.voterDao().upsert(tombstone)
        db.voterDao().upsert(Fixtures.entity(VOTER_1, firstName = "Revived", dirty = true, updatedAt = T3, revision = 7))
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME, 8,
                listOf(PushResult(VOTER_1, "applied", serverRecord = Fixtures.dto(VOTER_1, firstName = "Revived", updatedAt = T3, revision = 8))),
            )
        }

        engine().run()

        assertEquals(7L, api.pushRequests.single().changes.single().baseRevision)
        val stored = db.voterDao().get(VOTER_1)!!
        assertNull(stored.deletedAt)
        assertEquals("Revived", stored.firstName)
    }

    @Test
    fun `a phone clock far from server_time is flagged`() = runBlocking {
        deviceNow = Instant.parse("2026-11-11T13:00:00Z")

        val summary = engine().run()

        assertTrue(summary.clockSkew)
    }

    @Test
    fun `a phone clock close to server_time is not flagged`() = runBlocking {
        deviceNow = Instant.parse("2026-11-11T12:02:00Z")

        assertFalse(engine().run().clockSkew)
    }

    @Test
    fun `stale-snapshot approve keeps submitted values until pull applies server row`() = runBlocking {
        val dao = db.voterDao()
        // pendingServerJson is the pre-approval server row (stale), not the approved result.
        val staleJson = SyncJson.json.encodeToString(
            VoterDto.serializer(),
            Fixtures.dto(firstName = "StaleOld", party = "TDP", revision = 2),
        )
        dao.upsert(
            Fixtures.entity(VOTER_1, "SubmittedEdit", dirty = false, updatedAt = T2, party = "BJP", revision = 2)
                .copy(
                    localRevision = 4L,
                    pendingSubmittedRevision = 4L,
                    pendingChangeRequestId = 70L,
                    pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                    pendingServerJson = staleJson,
                ),
        )
        api.myRequests = ChangeRequestPageDto(items = listOf(ChangeRequestDto(70L, "approved")))
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 2, emptyList()) }
        // No pull page yet — simulate failed/empty pull after settle.
        api.pages.clear()
        engine().run()
        val afterApprove = dao.get(VOTER_1)!!
        assertEquals("SubmittedEdit", afterApprove.firstName)
        assertEquals("BJP", afterApprove.party)
        assertFalse(afterApprove.dirty)
        assertNull(afterApprove.pendingChangeRequestId)
        assertNull(afterApprove.pendingServerJson)

        // Next sync pull delivers the authoritative approved row.
        api.pages += page(
            Fixtures.dto(firstName = "ApprovedNorm", party = "BJP", revision = 11, updatedAt = T3),
            hasMore = false,
            serverRevision = 11,
        )
        dao.putState(SyncStateEntity(serverRevision = 0))
        engine().run()
        val afterPull = dao.get(VOTER_1)!!
        assertEquals("ApprovedNorm", afterPull.firstName)
        assertEquals(11L, afterPull.revision)
        assertFalse(afterPull.dirty)
    }

    @Test
    fun `absent pending id clears after consecutive complete misses`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "PendingMe", dirty = false, revision = 2)
                .copy(
                    pendingChangeRequestId = 404L,
                    pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                    pendingSubmittedRevision = 1L,
                    pendingAbsentCount = 0,
                ),
        )
        // total == items.size → complete response (0 == 0).
        api.myRequests = ChangeRequestPageDto(items = emptyList(), total = 0)
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 2, emptyList()) }
        engine().run()
        assertEquals(1, dao.get(VOTER_1)!!.pendingAbsentCount)
        engine().run()
        assertEquals(2, dao.get(VOTER_1)!!.pendingAbsentCount)
        assertEquals(404L, dao.get(VOTER_1)!!.pendingChangeRequestId)

        engine().run()
        val cleared = dao.get(VOTER_1)!!
        assertNull(cleared.pendingChangeRequestId)
        assertEquals(0, cleared.pendingAbsentCount)
        assertEquals(SyncMerge.PENDING_STATUS_UNKNOWN_NOTE, db.conflictDao().get(VOTER_1)!!.message)
    }

    @Test
    fun `incomplete settle page does not increment absent count`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "PendingMe", dirty = false, revision = 2)
                .copy(
                    pendingChangeRequestId = 405L,
                    pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                    pendingSubmittedRevision = 1L,
                ),
        )
        // total > items.size → truncated / incomplete; do not treat 405 as absent.
        api.onMyRequests = {
            ChangeRequestPageDto(
                items = listOf(ChangeRequestDto(999L, "pending")),
                total = 2,
            )
        }
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 2, emptyList()) }
        engine().run()
        assertEquals(0, dao.get(VOTER_1)!!.pendingAbsentCount)
        assertEquals(405L, dao.get(VOTER_1)!!.pendingChangeRequestId)
    }

    @Test
    fun `hard-delete pull discards dirty draft into Review conflict`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "UnsyncedEdit", dirty = true, updatedAt = T3, revision = 2, mobile = "9000000099")
                .copy(localRevision = 5L),
        )
        // Keep the row dirty through push so the pull path sees the unsynced draft.
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME,
                2,
                listOf(PushResult(VOTER_1, ResultStatus.SERVER_ERROR, message = "retry")),
            )
        }
        api.pages += page(
            Fixtures.dto(firstName = "Leaked", mobile = "9000000009", revision = 20, updatedAt = T3)
                .copy(deletedAt = T3, hardDeletedAt = T3),
            hasMore = false,
            serverRevision = 20,
        )
        engine().run()
        val stored = dao.get(VOTER_1)!!
        assertNotNull(stored.deletedAt)
        assertEquals("", stored.firstName)
        assertNull(stored.mobile)
        assertFalse(stored.dirty)
        val note = db.conflictDao().get(VOTER_1)!!
        assertEquals(SyncMerge.KIND_HARD_DELETED, note.kind)
        assertEquals(SyncMerge.HARD_DELETE_DISCARDED_EDIT_NOTE, note.message)
        assertNull(note.serverJson)
        val meta = ConflictDiff.decodeMeta(note.localJson)
        assertNotNull(meta)
        assertTrue(meta!!.changedFields.contains("first_name"))
        assertTrue(meta.localValues.isEmpty())
        assertFalse(note.localJson!!.contains("UnsyncedEdit"))
        assertFalse(note.localJson!!.contains("9000000099"))
    }

    @Test
    fun `hard-delete push conflict tombstones dirty draft into Review`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "UnsyncedEdit", dirty = true, updatedAt = T3, revision = 2, mobile = "9000000099")
                .copy(localRevision = 4L),
        )
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME,
                20,
                listOf(
                    PushResult(
                        voterId = VOTER_1,
                        status = ResultStatus.CONFLICT,
                        message = "gone",
                        serverRevision = 20,
                        serverRecord = Fixtures.dto(firstName = "Leaked", mobile = "9000000009", revision = 20)
                            .copy(deletedAt = T3, hardDeletedAt = T3),
                    ),
                ),
            )
        }
        engine().run()
        val stored = dao.get(VOTER_1)!!
        assertNotNull(stored.deletedAt)
        assertEquals("", stored.firstName)
        assertNull(stored.mobile)
        val note = db.conflictDao().get(VOTER_1)!!
        assertEquals(SyncMerge.KIND_HARD_DELETED, note.kind)
        assertEquals(SyncMerge.HARD_DELETE_DISCARDED_EDIT_NOTE, note.message)
        assertNull(note.serverJson)
        val meta = ConflictDiff.decodeMeta(note.localJson)!!
        assertTrue(meta.changedFields.contains("first_name"))
        assertTrue(meta.localValues.isEmpty())
        assertFalse(note.localJson!!.contains("UnsyncedEdit"))
        assertFalse(note.localJson!!.contains("9000000099"))
        assertFalse(note.localJson!!.contains("9000000009"))
    }

    @Test
    fun `create during pull keeps dirty draft when capture is missing`() = runBlocking {
        val dao = db.voterDao()
        val midPullApi = object : SyncApi {
            override suspend fun push(request: PushRequest) =
                PushResponse(FakeSyncApi.SERVER_TIME, 5, emptyList())

            override suspend fun pull(since: Long, limit: Int): PullResponse {
                // Mid-pull create: row appears after the before-map was built.
                dao.upsert(
                    Fixtures.entity(VOTER_3, "MidPullCreate", dirty = true, updatedAt = T3, revision = 0)
                        .copy(localRevision = 2L),
                )
                return page(
                    Fixtures.dto(VOTER_3, firstName = "ServerWins", revision = 15, updatedAt = T2),
                    hasMore = false,
                    serverRevision = 15,
                )
            }

            override suspend fun myChangeRequests(page: Int, pageSize: Int, ids: List<Long>?) =
                ChangeRequestPageDto()
        }
        SyncEngine(db, midPullApi, "android-test", now = { T3 }, nowInstant = { deviceNow }).run()
        val kept = dao.get(VOTER_3)!!
        assertEquals("MidPullCreate", kept.firstName)
        assertTrue(kept.dirty)
    }

    @Test
    fun `settle fetch failure increments settleErrors and leaves pending intact`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "PendingMe", dirty = false, revision = 2)
                .copy(pendingChangeRequestId = 55L, pendingApprovalStatus = ResultStatus.PENDING_APPROVAL),
        )
        api.onMyRequests = { throw java.io.IOException("network down") }
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 2, emptyList()) }
        val summary = engine().run()
        assertEquals(1, summary.settleErrors)
        assertEquals(55L, dao.get(VOTER_1)!!.pendingChangeRequestId)
    }

    @Test
    fun `server_error parks draft under Review after consecutive failures`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "RetryMe", dirty = true, updatedAt = T3, revision = 2)
                .copy(localRevision = 1L, serverErrorCount = SyncMerge.SERVER_ERROR_LIMIT - 1),
        )
        api.onPush = {
            PushResponse(
                FakeSyncApi.SERVER_TIME,
                2,
                listOf(PushResult(VOTER_1, ResultStatus.SERVER_ERROR, message = "db")),
            )
        }
        engine().run()
        val stored = dao.get(VOTER_1)!!
        assertFalse(stored.dirty)
        assertTrue(stored.parked)
        assertEquals(0, stored.serverErrorCount)
        assertEquals(SyncMerge.SERVER_ERROR_PARKED_NOTE, db.conflictDao().get(VOTER_1)!!.message)
        assertNull(db.conflictDao().get(VOTER_1)!!.serverJson)
        // Parked (dirty=false) — later syncs must not re-push endlessly.
        api.pushRequests.clear()
        engine().run()
        assertEquals(0, api.pushRequests.size)
    }

    @Test
    fun `parked draft survives pull of newer revision`() = runBlocking {
        val dao = db.voterDao()
        dao.upsert(
            Fixtures.entity(VOTER_1, "ParkedEdit", dirty = false, updatedAt = T1, party = "BJP", revision = 2)
                .copy(parked = true, localRevision = 3L),
        )
        dao.putState(SyncStateEntity(serverRevision = 2))
        api.pages += page(
            Fixtures.dto(firstName = "ServerNew", party = "INC", revision = 9, updatedAt = T3),
            hasMore = false,
            serverRevision = 9,
        )
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 9, emptyList()) }
        engine().run()
        val kept = dao.get(VOTER_1)!!
        assertEquals("ParkedEdit", kept.firstName)
        assertEquals("BJP", kept.party)
        assertTrue(kept.parked)
        assertEquals(9L, kept.revision)
    }

    @Test
    fun `pending refresh chunks request ids above 100`() = runBlocking {
        val dao = db.voterDao()
        val ids = (1L..101L).toList()
        for (id in ids) {
            val voterId = "ZZZ%07d".format(id)
            dao.upsert(
                Fixtures.entity(voterId, "P$id", dirty = false, revision = 1)
                    .copy(
                        pendingChangeRequestId = id,
                        pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                    ),
            )
        }
        api.onMyRequests = { requested ->
            ChangeRequestPageDto(
                items = (requested ?: emptyList()).map { ChangeRequestDto(it, "pending") },
            )
        }
        api.onPush = { PushResponse(FakeSyncApi.SERVER_TIME, 1, emptyList()) }
        engine().run()
        assertEquals(2, api.requestedIds.size)
        assertEquals(100, api.requestedIds[0]!!.size)
        assertEquals(1, api.requestedIds[1]!!.size)
        val seen = api.requestedIds.mapNotNull { it }.flatten().toSet()
        assertEquals(ids.toSet(), seen)
    }
}
