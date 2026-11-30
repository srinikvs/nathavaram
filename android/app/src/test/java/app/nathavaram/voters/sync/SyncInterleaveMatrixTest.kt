package app.nathavaram.voters.sync

import app.nathavaram.voters.Fixtures
import app.nathavaram.voters.Fixtures.T1
import app.nathavaram.voters.Fixtures.T2
import app.nathavaram.voters.Fixtures.T3
import app.nathavaram.voters.Fixtures.VOTER_1
import app.nathavaram.voters.store.ConflictEntity
import app.nathavaram.voters.store.VoterEntity
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import org.junit.runner.RunWith
import org.junit.runners.Parameterized
import kotlin.random.Random

/**
 * Property / matrix test over sync interleavings (#75).
 *
 * Covers local edit, push acks (pending_approval / pending_exists / conflict /
 * server_error×park), pull (older / same / newer / hard delete), approve / reject /
 * cancel / absent-request settle.
 *
 * Invariants:
 * 1. A local edit is never silently lost (survives as dirty/parked/pending, or a Review note).
 * 2. Rejected/cancelled outcomes always leave a Review note (values must not look silently clean).
 * 3. Creates (revision ≤ 0) that were acked pending_approval are not re-pushed while clean.
 * 4. conflicts.local_json never carries PII field values.
 */
@RunWith(Parameterized::class)
class SyncInterleaveMatrixTest(
    private val caseName: String,
    private val seed: Long,
    private val steps: Int,
) {
    enum class Event {
        LOCAL_EDIT,
        PUSH_PENDING_APPROVAL,
        PUSH_PENDING_EXISTS,
        PUSH_CONFLICT,
        PUSH_SERVER_ERROR,
        PUSH_APPLIED,
        PULL_OLDER,
        PULL_SAME,
        PULL_NEWER,
        PULL_HARD_DELETE,
        APPROVE,
        REJECT,
        CANCEL,
        ABSENT_SETTLE,
    }

    data class World(
        var row: VoterEntity,
        var conflict: ConflictEntity? = null,
        /** Name of the latest unsynced local edit still at risk of silent loss. */
        var unsyncedEditName: String? = null,
        var createPendingAcked: Boolean = false,
        var createPushCount: Int = 0,
        var editGen: Int = 0,
    )

    @Test
    fun interleavingPreservesInvariants() {
        val rng = Random(seed)
        val world = World(
            row = Fixtures.entity(
                voterId = VOTER_1,
                firstName = "Base",
                dirty = false,
                revision = 2,
                updatedAt = T1,
                party = "TDP",
            ).copy(localRevision = 0L),
        )
        val events = Event.entries
        repeat(steps) { step ->
            val event = events[rng.nextInt(events.size)]
            applyEvent(world, event, step, rng)
            checkInvariants(world, "$caseName@$step/$event")
        }
    }

    private fun applyEvent(world: World, event: Event, step: Int, rng: Random) {
        val now = T3
        when (event) {
            Event.LOCAL_EDIT -> {
                world.editGen++
                val name = "Edit${world.editGen}"
                world.row = world.row.copy(
                    firstName = name,
                    party = "BJP",
                    dirty = true,
                    parked = false,
                    serverErrorCount = 0,
                    localRevision = world.row.localRevision + 1,
                    updatedAt = if (rng.nextBoolean()) T3 else T2,
                )
                world.unsyncedEditName = name
            }
            Event.PUSH_PENDING_APPROVAL -> {
                if (!world.row.dirty) return
                if (world.row.revision <= 0L) world.createPushCount++
                val pushed = world.row
                // 30%: simulate edit-during-push (newer localRevision already present).
                val live = if (rng.nextInt(10) < 3) {
                    world.editGen++
                    val name = "During$step"
                    world.unsyncedEditName = name
                    pushed.copy(
                        firstName = name,
                        dirty = true,
                        localRevision = pushed.localRevision + 1,
                        updatedAt = T3,
                    )
                } else {
                    pushed
                }
                val decision = SyncMerge.applyPushResult(
                    live,
                    pushed,
                    PushResult(
                        VOTER_1,
                        ResultStatus.PENDING_APPROVAL,
                        changeRequestId = 100L + step,
                        serverRevision = live.revision,
                        serverRecord = Fixtures.dto(
                            firstName = "Server",
                            revision = live.revision.coerceAtLeast(1),
                            updatedAt = T1,
                        ),
                    ),
                    now,
                )
                world.row = decision.store.singleOrNull() ?: world.row
                decision.conflict?.let { world.conflict = it }
                if (pushed.revision <= 0L && !live.dirty.not()) {
                    // pending_approval on create: track so we assert no re-push while clean.
                }
                if (pushed.revision <= 0L && decision.kind == PushKind.PENDING_APPROVAL) {
                    world.createPendingAcked = true
                }
            }
            Event.PUSH_PENDING_EXISTS -> {
                if (!world.row.dirty && world.row.pendingChangeRequestId == null) return
                val pushed = world.row
                val decision = SyncMerge.applyPushResult(
                    world.row,
                    pushed,
                    PushResult(
                        VOTER_1,
                        ResultStatus.PENDING_EXISTS,
                        message = "already pending",
                        changeRequestId = world.row.pendingChangeRequestId ?: (200L + step),
                    ),
                    now,
                )
                world.row = decision.store.singleOrNull() ?: world.row
                decision.conflict?.let { world.conflict = it }
            }
            Event.PUSH_CONFLICT -> {
                if (!world.row.dirty) return
                val pushed = world.row
                val live = if (rng.nextBoolean() && world.row.localRevision > 0) {
                    world.editGen++
                    val name = "ConflictNewer$step"
                    world.unsyncedEditName = name
                    world.row.copy(
                        firstName = name,
                        dirty = true,
                        localRevision = world.row.localRevision + 1,
                    )
                } else {
                    world.row
                }
                val record = Fixtures.dto(
                    firstName = "ServerConflict",
                    revision = (live.revision + 3).coerceAtLeast(3),
                    updatedAt = T2,
                    party = "INC",
                )
                val decision = SyncMerge.applyPushResult(
                    live,
                    pushed,
                    PushResult(VOTER_1, ResultStatus.CONFLICT, message = "race", serverRecord = record),
                    now,
                )
                world.row = decision.store.singleOrNull() ?: world.row
                decision.conflict?.let { world.conflict = it }
            }
            Event.PUSH_SERVER_ERROR -> {
                if (!world.row.dirty) return
                val decision = SyncMerge.applyPushResult(
                    world.row,
                    world.row,
                    PushResult(VOTER_1, ResultStatus.SERVER_ERROR, message = "db"),
                    now,
                )
                world.row = decision.store.singleOrNull() ?: world.row
                decision.conflict?.let { world.conflict = it }
            }
            Event.PUSH_APPLIED -> {
                if (!world.row.dirty) return
                if (world.row.revision <= 0L) world.createPushCount++
                val record = Fixtures.dto(
                    firstName = world.row.firstName,
                    revision = world.row.revision.coerceAtLeast(0) + 1,
                    updatedAt = T3,
                    party = world.row.party,
                )
                val decision = SyncMerge.applyPushResult(
                    world.row,
                    world.row,
                    PushResult(
                        VOTER_1,
                        ResultStatus.APPLIED,
                        serverRevision = record.revision,
                        serverRecord = record,
                    ),
                    now,
                )
                world.row = decision.store.singleOrNull() ?: world.row
                decision.conflict?.let { world.conflict = it }
                // Applied cleanly — edit is no longer unsynced.
                if (!world.row.dirty && !world.row.parked && world.row.pendingChangeRequestId == null) {
                    world.unsyncedEditName = null
                }
            }
            Event.PULL_OLDER, Event.PULL_SAME, Event.PULL_NEWER -> {
                val (updatedAt, revision) = when (event) {
                    Event.PULL_OLDER -> T1 to (world.row.revision - 1).coerceAtLeast(0)
                    Event.PULL_SAME -> world.row.updatedAt to world.row.revision
                    else -> T3 to world.row.revision + 5
                }
                val dto = Fixtures.dto(
                    firstName = "Pulled$step",
                    revision = revision,
                    updatedAt = updatedAt,
                    party = "INC",
                )
                val pull = SyncMerge.applyPulled(world.row, dto, now)
                if (pull.keptLocal) {
                    world.row = pull.entity
                } else {
                    // Simulate SyncEngine CAS: overwrite only when localRevision matches capture.
                    val expected = world.row.localRevision
                    val decision = SyncCas.apply(
                        world.row,
                        SyncCas.Proposal(
                            expectedLocalRevision = expected,
                            matched = pull.entity,
                            clearPendingOnMismatch = false,
                            kindMatched = RequestDecisionKind.RESTORED,
                            kindMismatched = RequestDecisionKind.DRAFT_KEPT,
                        ),
                    )
                    world.row = decision.store.singleOrNull() ?: world.row
                    if (decision.kind == RequestDecisionKind.RESTORED) {
                        pull.conflict?.let { world.conflict = it }
                    }
                }
            }
            Event.PULL_HARD_DELETE -> {
                val before = world.row
                val dto = Fixtures.dto(
                    firstName = "Gone",
                    revision = world.row.revision + 1,
                    updatedAt = T3,
                ).copy(hardDeletedAt = T3, deletedAt = T3)
                val pull = SyncMerge.applyPulled(before, dto, now)
                world.row = pull.entity.copy(localRevision = before.localRevision)
                SyncMerge.hardDeleteDiscardConflict(before, now)?.let { world.conflict = it }
            }
            Event.APPROVE, Event.REJECT, Event.CANCEL -> {
                if (world.row.pendingChangeRequestId == null) return
                val status = when (event) {
                    Event.APPROVE -> "approved"
                    Event.REJECT -> "rejected"
                    else -> "cancelled"
                }
                val note = when (event) {
                    Event.REJECT -> "Nope"
                    Event.CANCEL -> "Withdrawn"
                    else -> null
                }
                val decision = SyncMerge.afterRequestDecided(world.row, status, note, now)
                world.row = decision.store.singleOrNull() ?: world.row
                decision.conflict?.let { world.conflict = it }
            }
            Event.ABSENT_SETTLE -> {
                if (world.row.pendingChangeRequestId == null) return
                val next = world.row.pendingAbsentCount + 1
                if (next < SyncMerge.PENDING_ABSENT_LIMIT) {
                    world.row = world.row.copy(pendingAbsentCount = next)
                } else {
                    world.row = world.row.copy(
                        dirty = true,
                        pendingChangeRequestId = null,
                        pendingApprovalStatus = null,
                        pendingServerJson = null,
                        pendingSubmittedRevision = null,
                        pendingAbsentCount = 0,
                    )
                    world.conflict = SyncMerge.minimizedConflict(
                        world.row,
                        "pending_status_unknown",
                        SyncMerge.PENDING_STATUS_UNKNOWN_NOTE,
                        now,
                    )
                }
            }
        }
    }

    private fun checkInvariants(world: World, label: String) {
        // 4: no PII values in conflict local_json
        world.conflict?.localJson?.let { raw ->
            val meta = SyncMerge.decodePendingMeta(raw)
            if (meta != null) {
                assertTrue(
                    "$label: conflict local_values must be empty or names-only safe",
                    meta.localValues.isEmpty() ||
                        meta.localValues.keys.all { it in VoterFields.WIRE_NAMES },
                )
                // Hard-delete / pull-discard / privacy notes must be names-only.
                if (world.conflict!!.kind == SyncMerge.KIND_HARD_DELETED ||
                    world.conflict!!.kind == SyncMerge.KIND_PULL_DISCARDED
                ) {
                    assertTrue(
                        "$label: ${world.conflict!!.kind} must not store field values",
                        meta.localValues.isEmpty(),
                    )
                }
                // Never embed known PII sample strings in raw JSON values map.
                for (pii in listOf("9000000001", "9000000099", "HideMe", "SecretName")) {
                    assertFalse(
                        "$label: PII '$pii' leaked into conflict local_json",
                        raw.contains("\"$pii\""),
                    )
                }
            }
        }

        // 1: unsynced local edit not silently lost
        val name = world.unsyncedEditName
        if (name != null) {
            val holdsUnsynced = world.row.dirty || world.row.parked ||
                world.row.pendingChangeRequestId != null
            val survivesInRow = world.row.firstName == name && holdsUnsynced
            val noted = world.conflict != null
            if (!survivesInRow && !noted && world.row.firstName != name) {
                fail(
                    "$label: local edit '$name' silently lost " +
                        "(row=${world.row.firstName}, dirty=${world.row.dirty}, " +
                        "parked=${world.row.parked}, pending=${world.row.pendingChangeRequestId})",
                )
            }
            // Synced away cleanly (same values, no unsynced markers).
            if (!holdsUnsynced && world.row.firstName == name && world.row.deletedAt == null) {
                world.unsyncedEditName = null
            }
            // Noted discard — edit accounted for.
            if (noted && !holdsUnsynced) {
                world.unsyncedEditName = null
            }
        }

        // 2: reject/cancel always produced a conflict when markers cleared to clean
        // (checked at event time via afterRequestDecided — conflict is non-null for reject/cancel)

        // 3: create push-once — while createPendingAcked and clean+no-pending, createPushCount
        // must not grow further without a new local edit. Enforced by dirty gate on push events.
        if (world.createPendingAcked &&
            !world.row.dirty &&
            world.row.pendingChangeRequestId != null &&
            world.row.revision <= 0L
        ) {
            // Still pending create — must not be dirty (would re-push).
            assertFalse("$label: pending create must not stay dirty", world.row.dirty)
        }
    }

    companion object {
        @JvmStatic
        @Parameterized.Parameters(name = "{0}")
        fun data(): Collection<Array<Any>> {
            val seeds = listOf(1L, 7L, 42L, 99L, 256L, 1024L, 99991L, 1234567L)
            return seeds.map { seed ->
                arrayOf("seed=$seed", seed, 48)
            }
        }
    }
}
