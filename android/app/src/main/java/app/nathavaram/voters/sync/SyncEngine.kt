package app.nathavaram.voters.sync

import androidx.room.withTransaction
import app.nathavaram.voters.store.AppDatabase
import app.nathavaram.voters.store.ConflictEntity
import app.nathavaram.voters.store.SyncStateEntity
import app.nathavaram.voters.domain.ClockSkew
import app.nathavaram.voters.domain.Timestamps
import java.time.Instant

/** The HTTP calls the engine needs. Faked in tests. */
interface SyncApi {
    suspend fun pull(since: Long, limit: Int): PullResponse
    suspend fun push(request: PushRequest): PushResponse
    /**
     * Change requests for the signed-in user. Prefer [ids] so pending markers beyond the
     * newest-100 window still settle; page/size remain for listing UIs.
     */
    suspend fun myChangeRequests(
        page: Int = 1,
        pageSize: Int = 100,
        ids: List<Long>? = null,
    ): ChangeRequestPageDto
}

data class SyncSummary(
    val applied: Int = 0,
    val conflicts: Int = 0,
    val validationErrors: Int = 0,
    val pulled: Int = 0,
    val clockSkew: Boolean = false,
    val serverErrors: Int = 0,
    /** Failures while settling pending request status (network/parse); not push server_error. */
    val settleErrors: Int = 0,
) {
    val needsAttention: Boolean get() = conflicts + validationErrors > 0
}

/**
 * Push dirty rows, settle pending approvals, then pull until `has_more` is false
 * (docs/SYNC.md, "What the Android client should do").
 *
 * Every server-driven write to a voter row goes through [SyncCas] inside a Room transaction,
 * comparing against the [localRevision] captured before the network call (or the
 * [pendingSubmittedRevision] recorded at submit).
 */
class SyncEngine(
    private val db: AppDatabase,
    private val api: SyncApi,
    private val deviceId: String,
    private val now: () -> String = { Timestamps.now() },
    private val nowInstant: () -> Instant = { Instant.now() },
) {
    private val dao = db.voterDao()
    private val conflictDao = db.conflictDao()

    private class Tally {
        var applied = 0
        var conflicts = 0
        var validationErrors = 0
        var pulled = 0
        var clockSkew = false
        var serverErrors = 0
        var settleErrors = 0
    }

    /** Snapshot of a row's CAS gate before a network call. */
    private data class CapturedRevision(
        val voterId: String,
        val requestId: Long?,
        val expectedLocalRevision: Long,
        val updatedAt: String,
    )

    suspend fun run(): SyncSummary {
        val tally = Tally()
        push(tally)
        refreshPendingApprovals(tally)
        pull(tally)
        return SyncSummary(
            tally.applied, tally.conflicts,
            tally.validationErrors, tally.pulled, tally.clockSkew, tally.serverErrors,
            tally.settleErrors,
        )
    }

    /**
     * Settle local pending markers by querying the specific request ids this phone holds.
     * Captures each row's expected [localRevision] (submitted revision) before the network call;
     * after the response, re-reads the live row and apply via [SyncCas] so an edit saved while
     * the request was in flight is never overwritten.
     *
     * Ids missing from a successful response increment [VoterEntity.pendingAbsentCount]; after
     * [SyncMerge.PENDING_ABSENT_LIMIT] the markers clear with a Review note. Settle fetch
     * failures increment [Tally.settleErrors] instead of failing silently.
     */
    private suspend fun refreshPendingApprovals(tally: Tally) {
        val pending = dao.pendingApprovalRows()
        if (pending.isEmpty()) return
        val ids = pending.mapNotNull { it.pendingChangeRequestId }.distinct()
        if (ids.isEmpty()) return
        val captured = pending.map {
            CapturedRevision(
                voterId = it.voterId,
                requestId = it.pendingChangeRequestId,
                expectedLocalRevision = it.pendingSubmittedRevision ?: it.localRevision,
                updatedAt = it.updatedAt,
            )
        }
        val byId = linkedMapOf<Long, ChangeRequestDto>()
        // Only count absences for ids from chunks whose response is clearly complete
        // (total equals items returned — no truncated page).
        val absenceEligible = mutableSetOf<Long>()
        try {
            for (chunk in ids.chunked(100)) {
                val page = api.myChangeRequests(ids = chunk)
                val complete = page.total == page.items.size
                for (item in page.items) byId[item.id] = item
                if (complete) {
                    for (id in chunk) {
                        if (id !in byId) absenceEligible.add(id)
                    }
                }
            }
        } catch (e: Exception) {
            if (e is kotlin.coroutines.cancellation.CancellationException) throw e
            tally.settleErrors++
            return
        }
        db.withTransaction {
            for (cap in captured) {
                val requestId = cap.requestId ?: continue
                val remote = byId[requestId]
                if (remote == null) {
                    if (requestId in absenceEligible) {
                        settleAbsentRequest(cap.voterId, requestId)
                    }
                    continue
                }
                when (remote.status) {
                    "pending" -> {
                        val live = dao.get(cap.voterId) ?: continue
                        if (live.pendingChangeRequestId != requestId) continue
                        if (live.pendingAbsentCount != 0) {
                            dao.upsert(live.copy(pendingAbsentCount = 0))
                        }
                    }
                    "approved", "rejected", "cancelled" -> {
                        // Always re-read inside the transaction (#68): a save during the
                        // network call must not be overwritten by the stale pre-call snapshot.
                        val live = dao.get(cap.voterId) ?: continue
                        if (live.pendingChangeRequestId != requestId) continue
                        if (live.updatedAt != cap.updatedAt) continue
                        val proposal = SyncMerge.proposeAfterRequestDecided(
                            live,
                            remote.status,
                            remote.reviewNote,
                            now(),
                            remote.reviewCode,
                        ).copy(expectedLocalRevision = cap.expectedLocalRevision)
                        val decision = SyncCas.apply(live, proposal)
                        if (decision.store.isNotEmpty()) dao.upsertAll(decision.store)
                        decision.conflict?.let { conflictDao.upsert(it) }
                    }
                }
            }
        }
    }

    /** Track consecutive absences; clear stuck Pending markers after the limit. */
    private suspend fun settleAbsentRequest(voterId: String, requestId: Long) {
        val live = dao.get(voterId) ?: return
        if (live.pendingChangeRequestId != requestId) return
        val next = live.pendingAbsentCount + 1
        if (next < SyncMerge.PENDING_ABSENT_LIMIT) {
            dao.upsert(live.copy(pendingAbsentCount = next))
            return
        }
        // Keep dirty so submitted values are not silently clean (#75 M4); Review note too.
        dao.upsert(
            live.copy(
                dirty = true,
                pendingChangeRequestId = null,
                pendingApprovalStatus = null,
                pendingServerJson = null,
                pendingSubmittedRevision = null,
                pendingAbsentCount = 0,
            ),
        )
        conflictDao.upsert(
            SyncMerge.minimizedConflict(
                live, "pending_status_unknown", SyncMerge.PENDING_STATUS_UNKNOWN_NOTE, now(),
            ),
        )
    }

    private suspend fun push(tally: Tally) {
        for (batch in dao.dirtyRows().chunked(PUSH_BATCH_LIMIT)) {
            // Capture localRevision of each pushed draft before the network call.
            val expectedById = batch.associate { it.voterId.uppercase() to it.localRevision }
            val response = api.push(PushRequest(deviceId, batch.map(SyncMerge::toPushChange)))
            noteServerTime(response.serverTime, tally)
            val sent = batch.associateBy { it.voterId.uppercase() }
            db.withTransaction {
                for (result in response.results) {
                    val key = result.voterId.uppercase()
                    val pushed = sent[key] ?: continue
                    val live = dao.get(pushed.voterId)
                    // Re-bind pushed snapshot's localRevision to the pre-network capture so a
                    // mid-flight edit is visible as live.localRevision != pushed.localRevision.
                    val pushedAtSend = pushed.copy(
                        localRevision = expectedById[key] ?: pushed.localRevision,
                    )
                    val decision = SyncMerge.applyPushResult(live, pushedAtSend, result, now())
                    persist(pushed.voterId, decision, tally)
                }
            }
        }
    }

    private suspend fun persist(voterId: String, decision: PushDecision, tally: Tally) {
        if (decision.store.isNotEmpty()) dao.upsertAll(decision.store)
        decision.conflict?.let { conflictDao.upsert(it) }
        if (decision.kind == PushKind.APPLIED) conflictDao.delete(voterId)
        when (decision.kind) {
            PushKind.APPLIED, PushKind.PENDING_APPROVAL -> tally.applied++
            PushKind.CONFLICT, PushKind.CONFLICT_DRAFT_KEPT, PushKind.FORBIDDEN, PushKind.PENDING_EXISTS ->
                tally.conflicts++
            PushKind.VALIDATION_ERROR -> tally.validationErrors++
            PushKind.SERVER_ERROR -> tally.serverErrors++
            PushKind.UNKNOWN -> Unit
        }
    }

    private suspend fun pull(tally: Tally) {
        // Load localRevision only for ids on each pulled page (#72) — not the whole table.
        var cursor = dao.cursor() ?: 0L
        while (true) {
            val page = api.pull(cursor, PULL_LIMIT)
            noteServerTime(page.serverTime, tally)
            val ids = page.changes.map { it.voterId }.distinct()
            val before = if (ids.isEmpty()) {
                emptyMap()
            } else {
                dao.localRevisionRows(ids).associate { it.voterId to it.localRevision }
            }
            val next = db.withTransaction {
                for (dto in page.changes) {
                    applyPulledCas(before[dto.voterId], dto)
                }
                val stored = page.changes.lastOrNull()?.revision ?: maxOf(cursor, page.serverRevision)
                dao.putState(SyncStateEntity(serverRevision = stored))
                stored
            }
            tally.pulled += page.changes.size
            if (!page.hasMore || next <= cursor) break
            cursor = next
        }
    }

    /**
     * Pull one change through [SyncCas]. Hard-delete tombstones always apply (PII must leave the
     * device). Other server copies apply only when [localRevision] still matches the pre-pull
     * capture (or the live row when we had no prior capture).
     */
    private suspend fun applyPulledCas(capturedRevision: Long?, dto: VoterDto) {
        val live = dao.get(dto.voterId)
        val stamp = now()
        val pull = SyncMerge.applyPulled(live, dto, stamp)
        if (live == null) {
            dao.upsert(pull.entity)
            return
        }
        if (dto.hardDeletedAt != null) {
            // Hard delete always scrubs PII; surface a Review note if a draft was discarded (#71).
            dao.upsert(pull.entity.copy(localRevision = live.localRevision))
            SyncMerge.hardDeleteDiscardConflict(live, stamp)?.let { conflictDao.upsert(it) }
            return
        }
        if (pull.keptLocal) {
            // applyPulled already kept the draft / pending / parked markers; persist revision bump.
            dao.upsert(pull.entity)
            return
        }
        // Row created mid-pull has no capture — treat dirty as CAS mismatch (#71).
        val expected = when {
            capturedRevision != null -> capturedRevision
            live.dirty || live.parked -> -1L
            else -> live.localRevision
        }
        val decision = SyncCas.apply(
            live,
            SyncCas.Proposal(
                expectedLocalRevision = expected,
                matched = pull.entity,
                clearPendingOnMismatch = false,
                kindMatched = RequestDecisionKind.RESTORED,
                kindMismatched = RequestDecisionKind.DRAFT_KEPT,
            ),
        )
        if (decision.store.isNotEmpty()) dao.upsertAll(decision.store)
        // Older dirty draft overwritten by server — persist names-only Review note (#75 M5).
        if (decision.kind == RequestDecisionKind.RESTORED) {
            pull.conflict?.let { conflictDao.upsert(it) }
        }
    }

    private fun noteServerTime(serverTime: String, tally: Tally) {
        if (ClockSkew.exceeds(serverTime, nowInstant())) tally.clockSkew = true
    }

    companion object {
        const val PUSH_BATCH_LIMIT = 500
        const val PULL_LIMIT = 500
    }
}
